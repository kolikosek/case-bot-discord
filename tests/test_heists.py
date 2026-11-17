from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from commands.game_store import GameStore, MAX_BALANCE
from commands.game_ui import coins
from commands.heist_store import HeistStore, LOCATIONS
from commands.heists import heist_frames, round_embed
from utils.common import UserError
from utils.config import open_database


class HeistStoreTests(unittest.TestCase):
    def test_vault_resumes_all_stages_after_restart_and_pays_once(self):
        specs = list(LOCATIONS.values())
        self.assertEqual([spec["cost"] for spec in specs], [10000, 25000, 60000, 125000, 220000, 350000, 550000, 800000])
        self.assertEqual([len(spec["games"]) for spec in specs], list(range(1, 9)))
        self.assertEqual([spec["seconds"] for spec in specs], [72, 68, 64, 63, 62, 61, 60, 59])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "heists.sqlite3"
            with closing(open_database(str(path))) as db:
                core = GameStore(db)
                store = HeistStore(core)
                with self.assertRaises(UserError):
                    store.start(1, 2, "vault", "unfunded", now=99)
                core.adjust(1, 2, 999000, 1, "fund")
                started = store.start(1, 2, "vault", "start", now=100)
                self.assertEqual(heist_frames(started, reveal=True, remaining=59), [])
                heist_id = started["id"]
                puzzles = json.loads(db.execute("SELECT puzzle FROM heist_rounds WHERE id=?", (heist_id,)).fetchone()[0])
                self.assertEqual(len({puzzle["kind"] for puzzle in puzzles}), 8)
                actions = [(stage, index, choice) for stage, puzzle in enumerate(puzzles)
                           for index, choice in enumerate(puzzle["answers"])]
                self.assertNotIn("answers", started)
                self.assertEqual((started["balance"], started["expires_at"]), (200000, 159))
                self.assertEqual(store.start(1, 2, "vault", "start", now=101)["balance"], 200000)
                with self.assertRaises(UserError):
                    store.start(1, 2, "shop", "other", now=101)
                store.answer(1, 2, heist_id, 0, actions[0][2], "first", now=102)

            with closing(open_database(str(path))) as db:
                core = GameStore(db)
                store = HeistStore(core)
                current = store.overview(1, 2, now=103)["active"]
                self.assertEqual(current["step"], 1)
                with self.assertRaises(UserError):
                    store.answer(1, 2, heist_id, 0, actions[0][2], "stale", now=103)
                last_step = len(actions) - 1
                for step, (stage, stage_step, choice) in enumerate(actions[1:], 1):
                    self.assertEqual((current["stage"], current["stage_step"]), (stage, stage_step))
                    # Finish after the previous 44-second deadline, inside the new limit.
                    answered_at = 150 if step == last_step else 103 + step
                    current = store.answer(1, 2, heist_id, step, choice, f"step-{step}", now=answered_at)
                self.assertEqual((current["status"], current["reward"], current["balance"]), ("success", 1500000, 1700000))
                self.assertIn(coins(current["reward"]), heist_frames(current)[0].description)
                store.answer(1, 2, heist_id, last_step, actions[-1][2], f"step-{last_step}", now=151)
                store.answer(1, 2, heist_id, last_step, actions[-1][2], "new-click", now=152)
                entries = core.history(1, 2)
                self.assertEqual(sum(row["kind"] == "heist_entry" for row in entries), 1)
                self.assertEqual(sum(row["kind"] == "heist_payout" for row in entries), 1)
                self.assertEqual(store.history(1, 2)[0]["status"], "success")
                self.assertEqual(store.history(2, 2), [])
                with self.assertRaises(UserError):
                    store.start(1, 2, "vault", "cooldown", now=153)

    def test_memory_preview_shows_order_only_before_the_buttons(self):
        with closing(open_database(":memory:")) as db:
            core = GameStore(db)
            core.adjust(1, 2, 60_000, 1, "fund")
            opened = HeistStore(core).start(1, 2, "museum", "start", now=100)
        frame, = heist_frames(opened, reveal=True, remaining=12)
        compact_frame, = heist_frames(opened, reveal=True, remaining=3)
        self.assertLess(compact_frame.duration, frame.duration)
        self.assertTrue(frame.description.endswith("\n".join(
            f"**{index}.** {symbol}" for index, symbol in enumerate(opened["preview"], 1)
        )))
        self.assertFalse(any(symbol in round_embed(opened).description for symbol in opened["preview"]))
        self.assertEqual(heist_frames(dict(opened, stage_step=1), reveal=True, remaining=12), [])

    def test_expired_bank_attempt_releases_reserved_payout(self):
        with closing(open_database(":memory:")) as db:
            core = GameStore(db)
            store = HeistStore(core)
            bank = LOCATIONS["bank"]
            core.adjust(1, 2, MAX_BALANCE - 1000 - bank["payout"] + bank["cost"], 1, "fund")
            started = store.start(1, 2, "bank", "bank", now=100)
            self.assertEqual(core.held_balance(1, 2), bank["payout"])
            with self.assertRaises(UserError):
                core.adjust(1, 2, 1, 1, "overflow")
            expired = store.answer(1, 2, started["id"], 0, 0, "late", now=100 + bank["seconds"])
            self.assertEqual((expired["status"], expired["reward"]), ("expired", 0))
            self.assertEqual(core.held_balance(1, 2), 0)
            core.adjust(1, 2, 1, 1, "after")
            self.assertEqual(core.account(1, 2)["balance"], MAX_BALANCE - bank["payout"] + 1)

    def test_old_museum_round_keeps_its_step_time_and_payout(self):
        with closing(open_database(":memory:")) as db:
            core = GameStore(db)
            store = HeistStore(core)
            puzzle = {"preview": ["A", "B", "C"], "options": ["A", "B", "C", "D"],
                      "answers": [0, 1, 2], "prompt": "Powtórz sekwencję."}
            with core.transaction():
                core.change_balance(1, 2, -150, "heist_entry", "old")
                db.execute("""INSERT INTO heist_rounds
                    (guild_id,user_id,location,status,step,cost,payout,expires_at,cooldown_until,puzzle)
                    VALUES (1,2,'museum','active',1,150,600,190,7300,?)""", (json.dumps(puzzle),))
            round_data = store.overview(1, 2, now=110)["active"]
            self.assertEqual((round_data["total_stages"], round_data["stage_step"], round_data["expires_at"]), (1, 1, 190))
            store.answer(1, 2, round_data["id"], 1, 1, "old-second", now=111)
            result = store.answer(1, 2, round_data["id"], 2, 2, "old-third", now=112)
            self.assertEqual((result["status"], result["reward"], result["balance"]), ("success", 600, 1450))
