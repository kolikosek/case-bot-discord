import unittest

from commands.events import CalendarStore, REMIND_BEFORE
from utils.common import UserError
from utils.config import open_database


class EventCalendarTests(unittest.TestCase):
    def setUp(self):
        self.db = open_database(":memory:")
        self.addCleanup(self.db.close)
        self.now = 1_800_000_000
        self.store = CalendarStore(self.db, lambda: self.now)
        row = self.store.create(10, 20, 30, "Turniej CS2", "", self.now + 3600, 1)
        self.store.bind(row["id"], 40)
        self.event = self.store.from_message(10, 40)

    def test_waitlist_promotes_first_signup_after_removal(self):
        self.assertEqual(self.store.join(self.event, 1), (None, True))
        self.assertEqual(self.store.join(self.event, 2), (1, True))
        self.assertEqual(self.store.join(self.event, 3), (2, True))
        self.assertEqual(self.store.join(self.event, 2), (1, False))
        self.assertTrue(self.store.leave(self.event, 1))
        self.assertFalse(self.store.leave(self.event, 1))
        self.assertEqual(self.store.signups(self.event), ([2], [3]))
        pending = self.store.pending()
        self.assertEqual([(row["user_id"], row["promotion_pending"]) for row in pending], [(2, 1)])
        self.assertTrue(self.store.claim(pending[0]))
        self.assertFalse(self.store.claim(pending[0]))

    def test_reminder_survives_restart_and_reserve_does_not_receive_it(self):
        self.store.join(self.event, 1)
        self.store.join(self.event, 2)
        self.assertEqual(self.store.pending(), [])
        self.now = self.event["starts_at"] - REMIND_BEFORE
        self.store = CalendarStore(self.db, lambda: self.now)
        reminder, = self.store.pending()
        self.assertEqual((reminder["user_id"], reminder["reminder_pending"]), (1, 1))
        self.assertTrue(self.store.claim(reminder))
        self.assertEqual(self.store.pending(), [])

    def test_start_and_cancellation_close_registration(self):
        self.store.join(self.event, 1)
        self.now = self.event["starts_at"] - 10
        notification, = self.store.pending()
        self.store.cancel(self.event)
        self.assertFalse(self.store.claim(notification))
        self.assertEqual(self.store.upcoming(10), [])
        cancelled = self.store.from_message(10, 40)
        with self.assertRaises(UserError):
            self.store.join(cancelled, 2)

        next_event = self.store.create(10, 20, 30, "Mecz", "", self.now + 60, 1)
        self.store.bind(next_event["id"], 41)
        self.now += 60
        self.store.advance()
        self.assertEqual(self.store.from_message(10, 41)["status"], "started")
        with self.assertRaises(UserError):
            self.store.from_message(11, 41)
