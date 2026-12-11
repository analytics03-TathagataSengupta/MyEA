import os
import unittest
from datetime import datetime
from unittest import mock

import assistant
import config
import features
import features.subscriptions as m
import store
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919876543210"
TEN = "9876543210"
ME = scope("AR000143", "Ritu Das")
PERSON = {"emp_code": "AR000143", "name": "Ritu Das", "designation": "", "department": "", "aliases": []}
MON_10 = datetime(2026, 12, 14, 10, 0)          # a Monday


def env(**kw):
    base = {"SUBSCRIPTIONS": "", "SUBSCRIPTIONS_MAX_PER_DAY": ""}
    base.update(kw)
    return mock.patch.dict(os.environ, base)


class ParseTest(unittest.TestCase):
    def test_forms(self):
        P = m.parse_schedule
        self.assertEqual(P("every Monday 10 am"), {"time": "10:00", "kind": "weekly", "days": [0]})
        self.assertEqual(P("daily 9:30"), {"time": "09:30", "kind": "daily"})
        self.assertEqual(P("weekdays 18:30"), {"time": "18:30", "kind": "weekdays"})
        self.assertEqual(P("mon-sat 18:30")["kind"], "weekdays")
        self.assertEqual(P("every mon,thu 5 pm"), {"time": "17:00", "kind": "weekly", "days": [0, 3]})
        self.assertEqual(P("monday to friday 9.30 am")["days"], [0, 1, 2, 3, 4])
        self.assertEqual(P("monthly on 1st at 10:00"), {"time": "10:00", "kind": "monthly", "date": 1})
        self.assertEqual(P("every month on 15 at 7 pm"), {"time": "19:00", "kind": "monthly", "date": 15})
        self.assertEqual(P("roj 9:00")["kind"], "daily")
        self.assertEqual(P("sombar 10am")["days"], [0])
        self.assertEqual(P("every day")["time"], m.DEFAULT_TIME)
        self.assertEqual(P("every sunday noon"), {"time": "12:00", "kind": "weekly", "days": [6]})

    def test_errors(self):
        for bad in ("", "sometimes", "weekly 10 am", "monthly at 10:00", "daily 25:00", "daily 13 pm"):
            with self.assertRaises(m.ScheduleError, msg=bad):
                m.parse_schedule(bad)

    def test_due_and_next(self):
        weekly = m.parse_schedule("every monday 10:00")
        self.assertEqual(m.due_slot(weekly, MON_10), MON_10)
        self.assertEqual(m.due_slot(weekly, MON_10.replace(minute=14)), MON_10)     # catch-up
        self.assertIsNone(m.due_slot(weekly, MON_10.replace(minute=15)))
        self.assertIsNone(m.due_slot(weekly, MON_10.replace(hour=9, minute=59)))
        self.assertIsNone(m.due_slot(weekly, datetime(2026, 12, 15, 10, 0)))         # Tuesday
        wd = m.parse_schedule("weekdays 10:00")
        self.assertIsNone(m.due_slot(wd, datetime(2026, 12, 13, 10, 0)))             # Sunday
        self.assertTrue(m.due_slot(wd, datetime(2026, 12, 12, 10, 0)))               # Saturday
        mo = m.parse_schedule("monthly on 31 at 10:00")
        self.assertTrue(m.due_slot(mo, datetime(2027, 2, 28, 10, 0)))               # last day of Feb
        self.assertIsNone(m.due_slot(mo, datetime(2027, 3, 30, 10, 0)))
        self.assertEqual(m.next_run(weekly, MON_10), datetime(2026, 12, 21, 10, 0))


class ToolTest(unittest.TestCase):
    def test_registered(self):
        with patch_all(FakeDB()):
            names = [t["name"] for t in features.tools_for(ME)]
        for n in ("sub_prepare_add", "sub_list", "sub_prepare_remove"):
            self.assertEqual(names.count(n), 1)
        self.assertIn("subscriptions_run", [j.name for j in features.jobs()])

    def test_add_list_remove_via_yes(self):
        with patch_all(FakeDB()) as sent:
            out = m.run(ME, PHONE, "sub_prepare_add", {"question": "PC pending list",
                                                         "schedule": "every monday 10 am"}, new_state())
            self.assertEqual(out["status"], "awaiting_confirmation")
            self.assertIn("every Monday at 10:00 AM", out["summary"])
            self.assertNotIn("subs." + TEN, sent["store"])               # nothing saved before YES
            pend = sent["store"]["pending." + PHONE]
            msg = features.execute(pend["action"], pend["params"], "AR000143", PHONE)
            self.assertIn("Saved scheduled report #1", msg)
            self.assertEqual(sent["store"]["subs.index"], [TEN])
            lst = m.run(ME, PHONE, "sub_list", {}, new_state())["subscriptions"]
            self.assertEqual((lst[0]["id"], lst[0]["question"], lst[0]["on"]), (1, "PC pending list", True))
            out = m.run(ME, PHONE, "sub_prepare_remove", {"id": 1}, new_state())
            pend = sent["store"]["pending." + PHONE]
            self.assertIn("Stopped", features.execute(pend["action"], pend["params"], "AR000143", PHONE))
            self.assertNotIn("subs." + TEN, sent["store"])
            self.assertEqual(sent["store"]["subs.index"], [])
            with self.assertRaises(tasks.ScopeError):
                m.run(ME, PHONE, "sub_prepare_remove", {"id": 1}, new_state())

    def test_max_five(self):
        with patch_all(FakeDB()) as sent:
            for i in range(5):
                m._add({"q": f"report {i}", "sched": m.parse_schedule("daily 09:00"), "emp": "AR000143"},
                       "AR000143", PHONE)
            with self.assertRaises(tasks.ScopeError):
                m.run(ME, PHONE, "sub_prepare_add", {"question": "x report", "schedule": "daily 9:00"}, new_state())
            self.assertIn("Not saved", m._add({"q": "six", "sched": m.parse_schedule("daily 09:00")},
                                              "AR000143", PHONE))
            self.assertEqual(len(sent["store"]["subs." + TEN]["items"]), 5)

    def test_bad_schedule_and_inert_phones(self):
        with patch_all(FakeDB()):
            with self.assertRaises(tasks.ScopeError):
                m.run(ME, PHONE, "sub_prepare_add", {"question": "my pending", "schedule": "whenever"}, new_state())
            for ph in ("sched-" + PHONE, "sim-" + PHONE, None):
                with self.assertRaises(tasks.ScopeError):
                    m.run(ME, ph, "sub_prepare_add", {"question": "my pending", "schedule": "daily 9:00"}, new_state())


def _answer(text="You have 3 pending.", silent=False, pdf=True):
    a = assistant.Answer(text=text, silent=silent, reason="x" if silent else "")
    if pdf and not silent:
        a.pdf = (b"%PDF", "pending.pdf")
        a.files = [(b"x", "a.xlsx", "application/vnd.ms-excel")]
    return a


class JobTest(unittest.TestCase):
    def setUp(self):
        self.p_async = mock.patch.object(m, "ASYNC", False)
        self.p_hist = mock.patch.object(store, "add_history", lambda *a: None)
        self.p_async.start()
        self.p_hist.start()

    def tearDown(self):
        self.p_async.stop()
        self.p_hist.stop()

    def _seed(self, sched="every monday 10:00", n=1, phone=PHONE):
        for i in range(n):
            m._add({"q": f"PC pending list {i}", "sched": m.parse_schedule(sched), "emp": "AR000143"},
                   "AR000143", phone)

    def test_off_switch(self):
        with env(SUBSCRIPTIONS="0"):
            self.assertFalse(m.subs_when(MON_10))
            with patch_all(FakeDB()):
                self.assertEqual(m.subs_run(MON_10), 0)
        with env():
            self.assertTrue(m.subs_when(MON_10))          # default ON

    def test_delivers_once_with_pdf_and_files(self):
        calls = []

        def fake_answer(sc, text, history, **kw):
            calls.append((sc.me["emp_code"], text, kw))
            return _answer()
        with env(), patch_all(FakeDB()) as sent, \
                mock.patch.object(tasks, "identify", lambda ph: dict(PERSON)), \
                mock.patch.object(tasks, "scope_for", lambda p, ph: ME), \
                mock.patch.object(assistant, "answer", fake_answer):
            self._seed()
            self.assertEqual(m.subs_run(MON_10), 1)
            self.assertEqual(m.subs_run(MON_10.replace(minute=1)), 0)       # same slot: never twice
            self.assertEqual(m.subs_run(MON_10.replace(hour=11)), 0)        # outside the catch-up window
        self.assertEqual(len(calls), 1)
        code, text, kw = calls[0]
        self.assertEqual(code, "AR000143")
        self.assertIn("Scheduled report #1", text)
        self.assertIn("read-only", text)
        self.assertTrue(kw["phone"].startswith("sched-"))                   # nothing staged on the real number
        self.assertEqual(len(sent["wa"]), 1)
        self.assertEqual(sent["wa"][0][0], PHONE)
        self.assertIn("Scheduled report #1", sent["wa"][0][1])
        self.assertIn("You have 3 pending.", sent["wa"][0][1])
        self.assertEqual([d[1] for d in sent["docs"]], ["pending.pdf", "a.xlsx"])
        self.assertEqual(sent["store"]["subs.sent.2026-12-14"], 1)

    def test_inactive_person_dropped(self):
        ans = mock.Mock()
        with env(), patch_all(FakeDB()) as sent, \
                mock.patch.object(tasks, "identify", lambda ph: None), \
                mock.patch.object(assistant, "answer", ans):
            self._seed(n=2)
            m.subs_run(MON_10)
        ans.assert_not_called()
        self.assertEqual(sent["wa"], [])
        self.assertNotIn("subs." + TEN, sent["store"])
        self.assertEqual(sent["store"]["subs.index"], [])

    def test_number_now_someone_else_dropped(self):
        other = dict(PERSON, emp_code="AR000999")
        with env(), patch_all(FakeDB()) as sent, mock.patch.object(tasks, "identify", lambda ph: other):
            self._seed()
            m.subs_run(MON_10)
        self.assertNotIn("subs." + TEN, sent["store"])

    def test_three_failures_switch_off_and_tell(self):
        def boom(*a, **k):
            raise RuntimeError("model down")
        with env(), patch_all(FakeDB()) as sent, \
                mock.patch.object(tasks, "identify", lambda ph: dict(PERSON)), \
                mock.patch.object(tasks, "scope_for", lambda p, ph: ME), \
                mock.patch.object(assistant, "answer", boom):
            self._seed(sched="daily 10:00")
            for d in (14, 15, 16):
                m.subs_run(datetime(2026, 12, d, 10, 0))
            it = sent["store"]["subs." + TEN]["items"][0]
            self.assertFalse(it["active"])
            self.assertEqual(it["fails"], 3)
            self.assertEqual(len(sent["wa"]), 1)
            self.assertIn("switched it off", sent["wa"][0][1])
            self.assertEqual(m.subs_run(datetime(2026, 12, 17, 10, 0)), 0)      # stays off

    def test_silent_answer_counts_as_failure_and_success_resets(self):
        answers = [_answer(silent=True), _answer(pdf=False)]
        with env(), patch_all(FakeDB()) as sent, \
                mock.patch.object(tasks, "identify", lambda ph: dict(PERSON)), \
                mock.patch.object(tasks, "scope_for", lambda p, ph: ME), \
                mock.patch.object(assistant, "answer", lambda *a, **k: answers.pop(0)):
            self._seed(sched="daily 10:00")
            m.subs_run(datetime(2026, 12, 14, 10, 0))
            self.assertEqual(sent["store"]["subs." + TEN]["items"][0]["fails"], 1)
            m.subs_run(datetime(2026, 12, 15, 10, 0))
            self.assertEqual(sent["store"]["subs." + TEN]["items"][0]["fails"], 0)
        self.assertEqual(len(sent["wa"]), 1)

    def test_daily_cap(self):
        with env(SUBSCRIPTIONS_MAX_PER_DAY="2"), patch_all(FakeDB()) as sent, \
                mock.patch.object(tasks, "identify", lambda ph: dict(PERSON)), \
                mock.patch.object(tasks, "scope_for", lambda p, ph: ME), \
                mock.patch.object(assistant, "answer", lambda *a, **k: _answer(pdf=False)):
            self._seed(n=3)
            m.subs_run(MON_10)
        self.assertEqual(len(sent["wa"]), 2)

    def test_paused_bot_skips_non_owner(self):
        ans = mock.Mock()
        with env(), patch_all(FakeDB()) as sent, \
                mock.patch.object(tasks, "identify", lambda ph: dict(PERSON)), \
                mock.patch.object(store, "paused_until", lambda: 9e9), \
                mock.patch.object(config, "OWNER_CODES", set()), \
                mock.patch.object(assistant, "answer", ans):
            self._seed()
            m.subs_run(MON_10)
        ans.assert_not_called()
        self.assertEqual(sent["wa"], [])

    def test_outage_is_not_a_failure(self):
        def down(ph):
            raise tasks.mcp_client.NotConnected("x")
        with env(), patch_all(FakeDB()) as sent, mock.patch.object(tasks, "identify", down):
            self._seed()
            m.subs_run(MON_10)
            self.assertEqual(sent["store"]["subs." + TEN]["items"][0]["fails"], 0)


if __name__ == "__main__":
    unittest.main()
