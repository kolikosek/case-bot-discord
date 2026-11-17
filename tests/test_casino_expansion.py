import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from commands.casino import BetModal, CasinoView, GAME_NAMES, game_embed, game_frames
from commands.casino_store import CasinoStore, PLINKO_NUMERATORS, SCHEMA
from commands.game_store import GameStore, MAX_BALANCE
from tests import test_casino as fixtures
from utils.common import UserError, migrate
from utils.config import open_database

deck = fixtures.deck


def fixed_rng(*values):
    iterator = iter(values)
    return patch("commands.casino_store.random.Random", return_value=SimpleNamespace(randrange=lambda _: next(iterator)))


class CasinoExpansionTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = CasinoStore(self.core)
        self.sequence = 0

    def req(self):
        self.sequence += 1
        return f"expanded-{self.sequence}"

    def test_stakes_above_old_limit_and_single_coin_are_accepted(self):
        self.core.adjust(1, 10, 1_000_000, 99, self.req())
        with fixed_rng(0):
            result = self.store.coinflip(1, 10, 100_001, "heads", self.req())
        self.assertEqual(result["payout"], 200_002)
        with fixed_rng(0):
            result = self.store.coinflip(1, 10, 1, "tails", self.req())
        self.assertEqual(result["payout"], 0)
        with fixed_rng(7):
            result = self.store.roulette(1, 10, 1, "red", self.req())
        self.assertEqual(result["payout"], 2)
        with fixed_rng(4, 4, 4):
            result = self.store.slots(1, 10, 1, self.req())
        self.assertEqual(result["payout"], 30)

    def test_odd_blackjack_stake_pays_exact_floor_without_even_restriction(self):
        with patch("commands.casino_store._deck", return_value=deck("A♠", "9♥", "K♣", "7♦")):
            result = self.store.blackjack_start(1, 10, 11, self.req())
        self.assertEqual((result["payout"], result["balance"]), (27, 1016))
        with patch("commands.casino_store._deck", return_value=deck("A♠", "9♥", "K♣", "7♦")):
            result = self.store.blackjack_start(1, 10, 1, self.req())
        self.assertEqual(result["payout"], 2)

    def test_coinflip_both_sides_are_winnable_and_only_matching_side_pays(self):
        for index, side in enumerate(("heads", "tails")):
            for choice in ("heads", "tails"):
                with self.subTest(side=side, choice=choice), fixed_rng(index):
                    result = self.store.coinflip(1, 10, 10, choice, self.req())
                self.assertEqual(result["side"], side)
                self.assertEqual(result["payout"], 20 if side == choice else 0)

    def test_dice_all_thirty_six_rolls_have_correct_winners_and_payouts(self):
        wins = {"under": 0, "seven": 0, "over": 0}
        self.core.adjust(1, 10, 10000, 99, self.req())
        for choice in wins:
            for first in range(6):
                for second in range(6):
                    with fixed_rng(first, second):
                        result = self.store.dice(1, 10, 1, choice, self.req())
                    total = first + second + 2
                    self.assertEqual(result["dice"], [first + 1, second + 1])
                    self.assertEqual(result["total"], total)
                    expected = total < 7 if choice == "under" else total > 7 if choice == "over" else total == 7
                    self.assertEqual(result["payout"], (5 if choice == "seven" else 2) if expected else 0)
                    wins[choice] += bool(result["payout"])
        self.assertEqual(wins, {"under": 15, "seven": 6, "over": 15})

    def test_plinko_all_nine_slots_and_half_payout_use_exact_integer_arithmetic(self):
        self.core.adjust(1, 10, 10000, 99, self.req())
        for slot, numerator in enumerate(PLINKO_NUMERATORS):
            path = [1] * slot + [0] * (8 - slot)
            with self.subTest(slot=slot), fixed_rng(*path):
                result = self.store.plinko(1, 10, 101, self.req())
            self.assertEqual(result["path"], path)
            self.assertEqual(result["slot"], slot)
            self.assertEqual(result["payout"], 101 * numerator // 2)
        stake = 2**53 + 3
        self.core.adjust(1, 10, stake * 6, 99, self.req())
        with fixed_rng(1, 1, 1, 0, 0, 0, 0, 0):
            result = self.store.plinko(1, 10, stake, self.req())
        self.assertEqual(result["payout"], stake // 2)
        self.assertEqual(type(result["payout"]), int)

    def test_invalid_choices_and_stakes_do_not_create_accounts(self):
        for stake in (0, -1, False, 1.5, "100"):
            for game in (self.store.coinflip, self.store.dice):
                with self.subTest(stake=stake, game=game.__name__), self.assertRaises(UserError):
                    game(1, 10, stake, "heads", self.req())
            with self.assertRaises(UserError):
                self.store.plinko(1, 10, stake, self.req())
        for choice in ("bad", None, [], True):
            for game in (self.store.coinflip, self.store.dice):
                with self.subTest(choice=choice, game=game.__name__), self.assertRaises(UserError):
                    game(1, 10, 1, choice, self.req())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts").fetchone()[0], 0)

    def test_entire_wallet_can_be_bet_but_overspending_rolls_back(self):
        with self.assertRaisesRegex(UserError, "Brakuje"):
            self.store.coinflip(1, 10, 1001, "heads", self.req())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts").fetchone()[0], 0)
        with fixed_rng(1):
            result = self.store.coinflip(1, 10, 1000, "heads", self.req())
        self.assertEqual(result["balance"], 0)

    def test_new_games_replay_same_result_without_second_debit_or_draw(self):
        for game, args, values in (("coinflip", (100, "heads"), (0,)), ("dice", (100, "seven"), (0, 5)),
                                   ("plinko", (100,), (0,) * 8)):
            request = self.req()
            with self.subTest(game=game), fixed_rng(*values):
                result = getattr(self.store, game)(1, 10, *args, request)
            with patch("commands.casino_store.random.Random", side_effect=AssertionError("reroll")):
                retried = getattr(self.store, game)(1, 10, *args, request)
            self.assertEqual(retried, result)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM casino_games").fetchone()[0], 3)
        self.assertEqual(len(self.store.history(1, 10)), 3)

    def test_new_game_payout_error_rolls_back_stake_wallet_record_and_ledger(self):
        original = self.core.change_balance

        def change(guild, user, delta, kind, reference, actor=None):
            if kind == "casino_payout":
                raise OSError("injected payout failure")
            return original(guild, user, delta, kind, reference, actor)
        self.core.account(1, 10)
        for game, args, values in (("coinflip", (100, "heads"), (0,)), ("dice", (100, "seven"), (0, 5)),
                                   ("plinko", (100,), (0,) * 8)):
            with self.subTest(game=game), fixed_rng(*values), patch.object(self.core, "change_balance", side_effect=change), self.assertRaises(OSError):
                getattr(self.store, game)(1, 10, *args, self.req())
            self.assertEqual(self.core.account(1, 10)["balance"], 1000)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM casino_games").fetchone()[0], 0)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_ledger").fetchone()[0], 1)

    def test_technical_overflow_is_rejected_before_any_bet_record(self):
        self.core.adjust(1, 10, MAX_BALANCE - 1000, 99, self.req())
        for game, args in (("coinflip", (1, "heads")), ("dice", (1, "seven")), ("plinko", (1,))):
            with self.subTest(game=game), self.assertRaisesRegex(UserError, "techniczny"):
                getattr(self.store, game)(1, 10, *args, self.req())
        self.assertEqual(self.core.account(1, 10)["balance"], MAX_BALANCE)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM casino_games").fetchone()[0], 0)

    def test_old_minimum_schema_migrates_and_real_restart_preserves_active_hand(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "casino.sqlite3")
            db = open_database(path)
            core = GameStore(db)
            migrate(db, "casino", 1, SCHEMA.replace("stake>=1", "stake>=10"))
            old = CasinoStore.__new__(CasinoStore)
            old.core, old.db = core, db
            with fixed_rng(0):
                finished = old.coinflip(1, 10, 10, "heads", "old-finished")
            with patch("commands.casino_store._deck", return_value=deck("10♠", "9♥", "8♣", "7♦", "10♠")):
                active = old.blackjack_start(1, 10, 100, "old-active", now=100)
            raw = db.execute("SELECT state_json FROM casino_games WHERE id=?", (active["id"],)).fetchone()[0]
            ledger = db.execute("SELECT COUNT(*) FROM game_ledger").fetchone()[0]
            db.close()
            db = open_database(path)
            try:
                store = CasinoStore(GameStore(db))
                self.assertEqual(store.active(1, 10), active)
                self.assertEqual(store.get(1, 10, finished["id"]), finished)
                self.assertEqual(db.execute("SELECT state_json FROM casino_games WHERE id=?", (active["id"],)).fetchone()[0], raw)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM game_ledger").fetchone()[0], ledger)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                store.blackjack_action(1, 10, active["id"], "stand", "finish", now=101)
                with fixed_rng(0):
                    single = store.coinflip(1, 10, 1, "heads", "new-single")
                self.assertGreater(single["id"], active["id"])
                self.assertEqual(single["payout"], 2)
            finally:
                db.close()


class CasinoExpansionUiTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.CasinoUiTests.setUp
    asyncTearDown = fixtures.CasinoUiTests.asyncTearDown
    interaction = fixtures.CasinoUiTests.interaction

    async def test_all_retry_reuses_original_stake_after_win_loss_and_wallet_change(self):
        for user_id, side in ((10, 0), (11, 1)):
            interaction = self.interaction(user_id=user_id)
            with fixed_rng(side), patch("commands.casino.animate_frames", new_callable=AsyncMock):
                await self.cog.play(interaction, "coinflip", stake="all", choice="heads")
            result = self.cog.store.history(1, user_id)[0]
            self.core.adjust(1, user_id, 5000, 99, f"credit-{user_id}")
            before = self.core.account(1, user_id)["balance"]
            with patch("commands.casino_store.random.Random", side_effect=AssertionError("reroll")), \
                    patch("commands.casino.animate_frames", new_callable=AsyncMock):
                await self.cog.play(interaction, "coinflip", stake="all", choice="heads")
            self.assertEqual(self.cog.store.history(1, user_id)[0], result)
            self.assertEqual(self.core.account(1, user_id)["balance"], before)
            self.assertEqual(len(self.cog.store.history(1, user_id)), 1)
            with self.assertRaisesRegex(UserError, "innej operacji"):
                self.cog.store.coinflip(1, user_id, "all", "tails", str(interaction.id))
    async def test_ten_game_buttons_and_active_hand_controls_fit_discord(self):
        view = CasinoView(self.cog, 1, 10)
        active = CasinoView(self.cog, 1, 10, active_id=1)
        self.addCleanup(view.stop)
        self.addCleanup(active.stop)
        labels = {item.label for item in view.children}
        games = {name.split(" ", 1)[1] for name in GAME_NAMES.values()}
        self.assertEqual(len(games), 10)
        self.assertTrue(games <= labels)
        self.assertTrue({"Dobierz", "Pas"} <= {item.label for item in active.children})
        self.assertFalse(games & {item.label for item in active.children})
        self.assertLessEqual(len(view.to_components()), 5)

    async def test_replay_prefills_roulette_number_without_taking_stake(self):
        previous = self.cog.store.roulette(1, 10, 27, "number:13", "original")
        before = self.core.account(1, 10)["balance"]
        view = CasinoView(self.cog, 1, 10, previous_game=previous)
        self.addCleanup(view.stop)
        interaction = self.interaction()
        await view.replay.callback(interaction)
        modal = interaction.response.send_modal.call_args.args[0]
        self.addCleanup(modal.stop)
        self.assertEqual(modal.stake.default, "27")
        self.assertEqual(modal.number.default, "13")
        self.assertEqual(self.core.account(1, 10)["balance"], before)
        self.assertEqual(len(self.cog.store.history(1, 10)), 1)

    async def test_four_additional_games_save_payout_and_animate_the_draw(self):
        draws = (
            ("baccarat", "tie", SimpleNamespace(sample=lambda *_: ["9♠", "9♥", "J♣", "K♦"]), 88, "K♦", "Remis"),
            ("keno", "12", SimpleNamespace(sample=lambda *_: [3, 12, 20]), 66, "**12**", "Wylosowane liczby"),
            ("race", "wind", SimpleNamespace(sample=lambda *_: ["wind", "bolt", "comet", "spark"]), 38, "Wicher", "Zwycięzca"),
            ("wheel", None, SimpleNamespace(randrange=lambda _: 5), 5, "[0,5×]", "0,5×"),
        )
        for game, choice, rng, payout, last_frame, result in draws:
            with self.subTest(game=game):
                interaction = self.interaction()
                before = self.core.account(1, 10)["balance"]
                with patch("commands.casino_store.random.Random", return_value=rng), \
                        patch("commands.game_animation.asyncio.sleep", new_callable=AsyncMock):
                    await self.cog.play(interaction, game, stake=11, choice=choice)
                record = self.cog.store.history(1, 10)[0]
                self.assertEqual((record["game"], record["payout"], record["balance"]), (game, payout, before - 11 + payout))
                edits = interaction.edit_original_response.call_args_list
                self.assertEqual(len(edits), 8)
                self.assertIn(last_frame, edits[-2].kwargs["embed"].description)
                self.assertIn(result, str(edits[-1].kwargs["embed"].to_dict()))
                with patch("commands.casino_store.random.Random", side_effect=AssertionError("reroll")), \
                        patch("commands.game_animation.asyncio.sleep", new_callable=AsyncMock):
                    await self.cog.play(interaction, game, stake=11, choice=choice)
                self.assertEqual(self.cog.store.history(1, 10)[0], record)
                self.assertEqual(self.core.account(1, 10)["balance"], before - 11 + payout)

    async def test_all_aliases_bet_entire_wallet_and_single_coin_modal(self):
        for alias in ("all", "max", "wszystko", "ALL"):
            modal = BetModal(self.cog, 1, 10, "coinflip", "heads")
            self.addCleanup(modal.stop)
            modal.stake._value = alias
            before = self.core.account(1, 10)["balance"]
            with fixed_rng(0), patch("commands.casino.animate_frames", new_callable=AsyncMock):
                await modal.on_submit(self.interaction())
            latest = self.cog.store.history(1, 10)[0]
            self.assertEqual((latest["stake"], latest["payout"], latest["balance"]), (before, before * 2, before * 2))
            with self.assertRaisesRegex(UserError, "wysłany"):
                await modal.on_submit(self.interaction())
        modal = BetModal(self.cog, 1, 10, "plinko")
        self.addCleanup(modal.stop)
        modal.stake._value = "1"
        with fixed_rng(*(0,) * 8), patch("commands.casino.animate_frames", new_callable=AsyncMock):
            await modal.on_submit(self.interaction())
        self.assertEqual(self.cog.store.history(1, 10)[0]["stake"], 1)

    async def test_bet_modal_rejects_oversized_input_and_foreign_owner(self):
        modal = BetModal(self.cog, 1, 10, "coinflip", "heads")
        self.addCleanup(modal.stop)
        modal.stake._value = "1" * 5000
        with self.assertRaisesRegex(UserError, "Wpisz"):
            await modal.on_submit(self.interaction())
        modal.stake._value = "all"
        with self.assertRaisesRegex(UserError, "innej osoby"):
            await modal.on_submit(self.interaction(user_id=11))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM casino_games").fetchone()[0], 0)

    async def test_new_game_animations_end_at_saved_result_and_fit_embed_limits(self):
        games = []
        for name, args, values in (("coinflip", (10, "heads"), (0,)), ("dice", (10, "seven"), (0, 5)),
                                   ("plinko", (11,), (1, 1, 1, 0, 0, 0, 0, 0))):
            with fixed_rng(*values):
                game = getattr(self.cog.store, name)(1, 10, *args, f"ui-{name}")
            games.append(game)
            frames = game_frames(game)
            self.assertEqual(len(frames), 7)
            self.assertAlmostEqual(sum(frame.duration for frame in frames), 8.3)
            for frame in [game_embed(game), *frames]:
                self.assertLessEqual(len(frame), 6000)
                self.assertLessEqual(len(frame.fields), 25)
                self.assertTrue(all(len(field.value) <= 1024 for field in frame.fields))
        self.assertIn("Orzeł", games and str(game_embed(games[0]).to_dict()))
        self.assertIn("7", str(game_embed(games[1]).to_dict()))
        self.assertIn("0,5×", str(game_embed(games[2]).to_dict()))
