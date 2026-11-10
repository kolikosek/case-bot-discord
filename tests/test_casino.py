import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import discord

from commands.casino_store import CasinoStore, IDLE_SECONDS, score
from commands.casino import BetModal, Casino, CasinoView, game_embed, game_frames
from commands.game_store import GameStore, MAX_BALANCE
from utils.common import UserError
from utils.config import open_database


def deck(*draws):
    return list(reversed(draws))


class CasinoStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.core = GameStore(self.db)
        self.store = CasinoStore(self.core)
        self.sequence = 0

    def req(self):
        self.sequence += 1
        return f"casino-test-{self.sequence}"

    def number(self, value):
        return patch("commands.casino_store.random.Random", return_value=SimpleNamespace(randrange=lambda _: value))

    def start(self, *, stake=100, now=100, draws=("10♠", "9♥", "8♣", "7♦", "2♠", "10♦")):
        with patch("commands.casino_store._deck", return_value=deck(*draws)):
            return self.store.blackjack_start(1, 10, stake, self.req(), now=now)

    def test_aces_soft_hands_and_face_cards(self):
        self.assertEqual(score(["A♠", "A♥", "9♦"]), 21)
        self.assertEqual(score(["A♠", "A♥", "K♦"]), 12)
        self.assertEqual(score(["K♠", "Q♥", "J♦"]), 30)
        self.assertEqual(score(["A♠", "6♥"]), 17)

    def test_invalid_stakes_and_choices_cannot_create_accounts_or_debit(self):
        for stake in (0, -10, True, 12.5):
            with self.subTest(stake=stake), self.assertRaises(UserError):
                self.store.roulette(1, 10, stake, "red", self.req())
        for choice in ("number:-1", "number:37", "number:x", "green", None, []):
            with self.subTest(choice=choice), self.assertRaises(UserError):
                self.store.roulette(1, 10, 10, choice, self.req())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM game_accounts").fetchone()[0], 0)

    def test_roulette_zero_loses_parity_and_colour_but_number_wins(self):
        with self.number(0):
            for choice in ("red", "black", "even", "odd"):
                result = self.store.roulette(1, 10, 10, choice, self.req())
                self.assertEqual(result["payout"], 0)
            result = self.store.roulette(1, 10, 10, "number:00", self.req())
        self.assertEqual(result["number"], 0)
        self.assertEqual(result["payout"], 360)
        self.assertEqual(result["balance"], 1310)

    def test_roulette_winnings_include_stake_and_retries_do_not_reroll(self):
        request = self.req()
        with self.number(7):
            result = self.store.roulette(1, 10, 100, "red", request)
        with self.number(0):
            retried = self.store.roulette(1, 10, 100, "red", request)
        self.assertEqual(result, retried)
        self.assertEqual(result["payout"], 200)
        self.assertEqual(result["balance"], 1100)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM casino_games").fetchone()[0], 1)
        with self.assertRaises(UserError):
            self.store.roulette(1, 10, 200, "red", request)

    def test_slots_uniform_symbols_payout_once(self):
        request = self.req()
        with self.number(4):
            result = self.store.slots(1, 10, 10, request)
        self.assertEqual(result["symbols"], ["💎"] * 3)
        self.assertEqual(result["payout"], 300)
        self.assertEqual(self.store.slots(1, 10, 10, request), result)
        self.assertEqual(self.core.account(1, 10)["balance"], 1290)

    def test_natural_blackjack_pays_three_to_two_and_dealer_natural_loses(self):
        game = self.start(draws=("A♠", "9♥", "K♣", "7♦"))
        self.assertEqual((game["outcome"], game["payout"], game["balance"]), ("blackjack", 250, 1150))
        game = self.start(draws=("10♠", "A♥", "8♣", "K♦"))
        self.assertEqual((game["outcome"], game["payout"], game["balance"]), ("lose", 0, 1050))
        game = self.start(draws=("A♠", "A♥", "K♣", "K♦"))
        self.assertEqual((game["outcome"], game["payout"], game["balance"]), ("push", 100, 1050))

    def test_active_game_hides_deck_dealer_hole_and_seed(self):
        game = self.start()
        self.assertEqual(game["player"], ["10♠", "8♣"])
        self.assertEqual(game["dealer"], ["9♥"])
        self.assertEqual(game["player_score"], 18)
        self.assertNotIn("seed", game)
        self.assertNotIn("deck", game)
        self.assertNotIn("dealer_score", game)
        with self.assertRaises(UserError):
            self.store.roulette(1, 10, 10, "red", self.req())
        with self.assertRaises(UserError):
            self.start()

    def test_hit_stand_retries_and_fresh_request_after_settlement_do_not_pay_twice(self):
        game = self.start()
        request = self.req()
        hit = self.store.blackjack_action(1, 10, game["id"], "hit", request, now=101)
        self.assertEqual(hit["player_score"], 20)
        self.assertEqual(self.store.blackjack_action(1, 10, game["id"], "hit", request, now=102)["player"], hit["player"])
        finished = self.store.blackjack_action(1, 10, game["id"], "stand", self.req(), now=103)
        self.assertEqual((finished["outcome"], finished["dealer_score"], finished["payout"]), ("win", 26, 200))
        self.assertEqual(self.store.blackjack_action(1, 10, game["id"], "stand", self.req(), now=104), finished)
        self.assertEqual(self.store.blackjack_action(1, 10, game["id"], "hit", request, now=105), finished)
        self.assertEqual(self.core.account(1, 10)["balance"], 1100)

    def test_player_bust_never_draws_or_pays_dealer(self):
        game = self.start(draws=("K♠", "9♥", "Q♣", "7♦", "5♠"))
        result = self.store.blackjack_action(1, 10, game["id"], "hit", self.req(), now=101)
        self.assertEqual((result["outcome"], result["payout"], len(result["dealer"])), ("bust", 0, 2))

    def test_dealer_stands_on_soft_seventeen_and_equal_score_is_push(self):
        game = self.start(draws=("10♠", "A♥", "7♣", "6♦"))
        result = self.store.blackjack_action(1, 10, game["id"], "stand", self.req(), now=101)
        self.assertEqual((result["outcome"], result["dealer_score"], result["payout"]), ("push", 17, 100))

    def test_restart_can_resume_and_idle_game_auto_stands_once(self):
        game = self.start()
        reopened = CasinoStore(GameStore(self.db))
        self.assertEqual(reopened.active(1, 10), game)
        settled = reopened.expire(now=100 + IDLE_SECONDS)
        self.assertEqual(len(settled), 1)
        self.assertEqual(settled[0]["status"], "finished")
        balance = self.core.account(1, 10)["balance"]
        self.assertEqual(reopened.expire(now=1000), [])
        self.assertEqual(self.core.account(1, 10)["balance"], balance)

    def test_late_hit_becomes_auto_stand_and_cannot_reset_timeout(self):
        game = self.start()
        result = self.store.blackjack_action(1, 10, game["id"], "hit", self.req(), now=500)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(len(result["player"]), 2)

    def test_cross_user_and_cross_guild_cannot_access_or_play_game(self):
        game = self.start()
        for guild_id, user_id in ((1, 11), (2, 10)):
            with self.subTest(guild=guild_id, user=user_id), self.assertRaises(UserError):
                self.store.blackjack_action(guild_id, user_id, game["id"], "stand", self.req(), now=101)
        self.assertEqual(self.store.active(1, 10)["id"], game["id"])

    def test_balance_capacity_reserves_future_blackjack_payout(self):
        game = self.start(draws=("10♠", "9♥", "8♣", "7♦", "10♠"))
        self.assertEqual(self.core.held_balance(1, 10), 200)
        account = self.core.account(1, 10)
        delta = MAX_BALANCE - account["balance"]
        with self.assertRaises(UserError):
            self.core.adjust(1, 10, delta, 99, self.req())
        self.core.adjust(1, 10, delta - 200, 99, self.req())
        result = self.store.blackjack_action(1, 10, game["id"], "stand", self.req(), now=101)
        self.assertEqual(result["balance"], MAX_BALANCE)
        self.assertEqual(self.core.held_balance(1, 10), 0)

    def test_new_bet_is_rejected_before_any_debit_if_maximum_win_would_overflow(self):
        self.core.adjust(1, 10, MAX_BALANCE - 1005, 99, self.req())
        before = self.core.account(1, 10)["balance"]
        with self.assertRaises(UserError):
            self.store.roulette(1, 10, 10, "red", self.req())
        self.assertEqual(self.core.account(1, 10)["balance"], before)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM casino_games").fetchone()[0], 0)

    def test_failed_payout_rolls_back_bet_and_game_record(self):
        original = self.core.change_balance

        def fail(guild, user, delta, kind, reference, actor=None):
            if kind == "casino_payout":
                raise OSError("injected database failure")
            return original(guild, user, delta, kind, reference, actor)

        self.core.account(1, 10)
        with self.number(7), patch.object(self.core, "change_balance", side_effect=fail), self.assertRaises(OSError):
            self.store.roulette(1, 10, 100, "red", self.req())
        self.assertEqual(self.core.account(1, 10)["balance"], 1000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM casino_games").fetchone()[0], 0)

    def test_real_file_restart_keeps_exact_deck_and_settlement(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "casino.sqlite3")
            db = open_database(path)
            store = CasinoStore(GameStore(db))
            with patch("commands.casino_store._deck", return_value=deck("10♠", "9♥", "8♣", "7♦", "10♠")):
                game = store.blackjack_start(1, 10, 100, "start", now=100)
            db.close()
            db = open_database(path)
            store = CasinoStore(GameStore(db))
            self.assertEqual(store.active(1, 10), game)
            finished = store.blackjack_action(1, 10, game["id"], "stand", "stand", now=101)
            db.close()
            db = open_database(path)
            store = CasinoStore(GameStore(db))
            self.assertEqual(store.blackjack_action(1, 10, game["id"], "stand", "again", now=102), finished)
            self.assertEqual(store.core.account(1, 10)["balance"], 1100)
            db.close()


class Response:
    def __init__(self):
        self.done = False
        self.type = None
        self.send_modal = AsyncMock()

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True
        self.type = discord.InteractionResponseType.deferred_channel_message


class CasinoUiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.core = GameStore(self.db)
        self.bot = SimpleNamespace(game_store=self.core, settings=lambda _: {"economy_enabled": True})
        self.cog = Casino(self.bot)
        self.request = 100
        self.interactions = []

    async def asyncTearDown(self):
        await self.cog.cog_unload()
        for interaction in self.interactions:
            for call in interaction.edit_original_response.call_args_list:
                if (view := call.kwargs.get("view")) is not None:
                    view.stop()
        self.db.close()

    def interaction(self, user_id=10, guild_id=1):
        self.request += 1
        interaction = SimpleNamespace(id=self.request, guild_id=guild_id, user=SimpleNamespace(id=user_id), client=self.bot,
                                      response=Response(), edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()))
        self.interactions.append(interaction)
        return interaction

    async def test_private_view_ownership_and_active_game_controls(self):
        view = CasinoView(self.cog, 1, 10, active_id=1)
        self.addCleanup(view.stop)
        with self.assertRaises(UserError):
            await view.interaction_check(self.interaction(11))
        with self.assertRaises(UserError):
            await view.interaction_check(self.interaction(10, 2))
        labels = {item.label for item in view.children}
        self.assertTrue({"Dobierz", "Pas"} <= labels)
        self.assertNotIn("Ruletka", labels)

    async def test_roulette_settles_before_animation_then_shows_actual_result(self):
        interaction = self.interaction()
        observed = []

        async def edit(**kwargs):
            observed.append(kwargs)
            self.assertEqual(self.core.account(1, 10)["balance"], 1100)

        interaction.edit_original_response.side_effect = edit
        with patch("commands.casino_store.random.Random", return_value=SimpleNamespace(randrange=lambda _: 7)), \
                patch("commands.game_animation.asyncio.sleep", new_callable=AsyncMock):
            await self.cog.play(interaction, "roulette", stake=100, choice="red")
        self.assertEqual(len(observed), 8)
        self.assertTrue(all(frame["view"] is None for frame in observed[:-1]))
        self.assertIsInstance(observed[-1]["view"], CasinoView)
        self.assertIn("Wygrana", observed[-1]["embed"].description)
        self.assertFalse(self.cog.busy)

    async def test_duplicate_interaction_cannot_debit_again(self):
        interaction = self.interaction()
        with patch("commands.casino_store.random.Random", return_value=SimpleNamespace(randrange=lambda _: 7)), \
                patch("commands.casino.animate_frames", new_callable=AsyncMock):
            await self.cog.play(interaction, "roulette", stake=100, choice="red")
            await self.cog.play(interaction, "roulette", stake=100, choice="red")
        self.assertEqual(self.core.account(1, 10)["balance"], 1100)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM casino_games").fetchone()[0], 1)

    async def test_simultaneous_second_bet_does_not_change_wallet(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def animation(*args, **kwargs):
            started.set()
            await release.wait()

        with patch("commands.casino.animate_frames", side_effect=animation), \
                patch("commands.casino_store.random.Random", return_value=SimpleNamespace(randrange=lambda _: 7)):
            task = asyncio.create_task(self.cog.play(self.interaction(), "roulette", stake=100, choice="red"))
            await started.wait()
            with self.assertRaises(UserError):
                await self.cog.play(self.interaction(), "roulette", stake=100, choice="black")
            release.set()
            await task
        self.assertEqual(self.core.account(1, 10)["balance"], 1100)

    async def test_unload_cancels_animation_without_undoing_committed_win(self):
        started = asyncio.Event()

        async def animation(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch("commands.casino.animate_frames", side_effect=animation), \
                patch("commands.casino_store.random.Random", return_value=SimpleNamespace(randrange=lambda _: 7)):
            task = asyncio.create_task(self.cog.play(self.interaction(), "roulette", stake=100, choice="red"))
            await started.wait()
            await self.cog.cog_unload()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.core.account(1, 10)["balance"], 1100)
        self.assertFalse(self.cog.busy)
        self.assertFalse(self.cog.animations)

    async def test_failed_frame_still_attempts_saved_final_result(self):
        interaction = self.interaction()
        interaction.edit_original_response.side_effect = [OSError("unavailable"), None]
        with patch("commands.casino_store.random.Random", return_value=SimpleNamespace(randrange=lambda _: 7)):
            await self.cog.play(interaction, "roulette", stake=100, choice="red")
        self.assertEqual(interaction.edit_original_response.await_count, 2)
        self.assertEqual(self.core.account(1, 10)["balance"], 1100)

    async def test_all_game_frames_and_embeds_fit_discord_limits_without_hidden_cards(self):
        with patch("commands.casino_store._deck", return_value=deck("10♠", "9♥", "8♣", "7♦", "10♠")):
            game = self.cog.store.blackjack_start(1, 10, 100, "bj", now=100)
        for frame in [game_embed(game), *game_frames(game)]:
            self.assertLessEqual(len(frame), 6000)
            self.assertLessEqual(len(frame.fields), 25)
            self.assertTrue(all(len(field.value) <= 1024 for field in frame.fields))
            self.assertNotIn("7♦", str(frame.to_dict()))
        view = CasinoView(self.cog, 1, 10)
        self.addCleanup(view.stop)
        self.assertLessEqual(len(view.to_components()), 5)
