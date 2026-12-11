import os
import unittest
from datetime import datetime
from unittest import mock

import features
import features.lessons as m
from features import pc_desk
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919876543210"
TEN = "9876543210"
ME = scope("AR000143", "Ritu Das")
NOW = datetime(2026, 12, 11, 11, 30)        # Friday
JOINERS = [
    {"Emp_Code": "AR003001", "name": "NEHA ROY", "DOJ": "2026-12-01", "wa": "9876543210"},
    {"Emp_Code": "AR003002", "name": "Amit Sen", "DOJ": "20-11-2026", "wa": "98300 00001"},
    {"Emp_Code": "AR003003", "name": "Old Joiner", "DOJ": "2026-11-05", "wa": "9830000002"},    # 36 days
    {"Emp_Code": "AR003004", "name": "Future", "DOJ": "2026-12-20", "wa": "9830000003"},
    {"Emp_Code": "AR003005", "name": "No Phone", "DOJ": "2026-12-02", "wa": ""},
]


def env(**kw):
    base = {"LESSONS_NEW_JOINERS": "", "LESSONS_MAX": ""}
    base.update(kw)
    return mock.patch.dict(os.environ, base)


class LessonTest(unittest.TestCase):
    def test_every_lesson_builds_short_with_its_answer_inside(self):
        for k, spec in m.LESSONS.items():
            b = m.build(k)
            self.assertTrue(b["steps"], k)
            self.assertLessEqual(len(b["steps"]), m.MAX_LINES, k)
            self.assertLessEqual(sum(map(len, b["steps"])), m.MAX_CHARS + 200, k)
            text = " ".join(b["steps"]).lower()
            self.assertTrue(any(kw in text for kw in spec["check"][3]), f"{k}: answer not in the lesson")
            self.assertNotIn("right_answer", b)
        self.assertTrue(set(m.NEW_JOINER_ORDER) <= set(m.LESSONS))
        self.assertLessEqual(len(m.NEW_JOINER_ORDER), m.MAX_NEW_JOINER)

    def test_find_topic(self):
        self.assertEqual(m.find_topic("checklist"), "checklist")
        self.assertEqual(m.find_topic("support ticket"), "support_ticket")
        self.assertEqual(m.find_topic("how to apply leave"), "leave")
        self.assertEqual(m.find_topic("fms_time"), "fms_time")
        self.assertIsNone(m.find_topic("cricket"))

    def test_check_answer(self):
        self.assertTrue(m.check_answer("checklist", "B")[0])
        self.assertTrue(m.check_answer("checklist", "b)")[0])
        self.assertFalse(m.check_answer("checklist", "A")[0])
        self.assertTrue(m.check_answer("checklist", "it is delayed")[0])
        self.assertFalse(m.check_answer("checklist", "on time")[0])
        self.assertTrue(m.check_answer("delegation", "no")[0])
        self.assertFalse(m.check_answer("delegation", "yes")[0])
        self.assertTrue(m.check_answer("fms_time", "8.5 hours")[0])
        self.assertFalse(m.check_answer("fms_time", "24 hours")[0])
        self.assertTrue(m.check_answer("leave", "my reporting manager")[0])
        self.assertTrue(m.check_answer("login", "with a one-time code")[0])
        self.assertEqual(m.check_answer("checklist", "A")[1], "B) Delayed")

    def test_tools(self):
        with patch_all(FakeDB()) as sent:
            names = [t["name"] for t in features.tools_for(ME)]
            for n in ("lesson_list", "lesson_get", "lesson_answer", "lesson_stop"):
                self.assertEqual(names.count(n), 1)
            got = m.run(ME, PHONE, "lesson_get", {"topic": "checklist"}, new_state())
            self.assertEqual(got["topic"], "checklist")
            self.assertEqual(len(got["check"]["options"]), 2)
            self.assertNotIn("Delayed.", str(got["check"]))
            out = m.run(ME, PHONE, "lesson_answer", {"topic": "checklist", "answer": "B"}, new_state())
            self.assertTrue(out["correct"])
            self.assertEqual(sent["store"]["lesson." + TEN]["done"], {"checklist": True})
            lst = m.run(ME, PHONE, "lesson_list", {}, new_state())["lessons"]
            self.assertTrue(next(x for x in lst if x["topic"] == "checklist")["passed"])
            fms = m.run(ME, PHONE, "lesson_get", {"topic": "fms deadlines"}, new_state())
            self.assertIn("flowchart", fms["related"])

    def test_answer_without_topic_uses_last_daily_lesson(self):
        with patch_all(FakeDB()) as sent:
            sent["store"]["lesson." + TEN] = {"done": {}, "nj": {"sent": ["login", "fms_time"], "last": None}}
            out = m.run(ME, PHONE, "lesson_answer", {"answer": "A"}, new_state())
        self.assertEqual((out["topic"], out["correct"]), ("fms_time", True))


class NewJoinerJobTest(unittest.TestCase):
    def _run(self, db, days=1, **e):
        with env(**e), patch_all(db) as sent, mock.patch.object(pc_desk, "_holidays", lambda: frozenset()):
            out = [m.nj_run(NOW.replace(day=NOW.day + i)) for i in range(days)]
        return out, sent

    def test_off_by_default(self):
        db = FakeDB({"Employee_Master": JOINERS})
        self.assertFalse(m.nj_when(NOW))
        (n,), sent = self._run(db)
        self.assertEqual(n, 0)
        self.assertEqual(db.queries, [])
        with env(LESSONS_NEW_JOINERS="1"):
            self.assertTrue(m.nj_when(NOW))
            self.assertFalse(m.nj_when(NOW.replace(hour=11, minute=29)))
            self.assertFalse(m.nj_when(datetime(2026, 12, 13, 12, 0)))      # Sunday

    def test_sends_first_lesson_to_recent_joiners_only(self):
        db = FakeDB({"Employee_Master": JOINERS})
        (n,), sent = self._run(db, LESSONS_NEW_JOINERS="1")
        self.assertEqual(n, 2)
        self.assertEqual(sorted(to for to, _ in sent["wa"]), ["919830000001", PHONE])
        for _, text in sent["wa"]:
            self.assertIn("lesson 1 of 10", text)
            self.assertIn("Logging in", text)
            self.assertNotIn("2026-12-01", text)                  # the joining date is never shown
            self.assertNotIn("20-11-2026", text)
            self.assertIn("STOP", text)
        q = db.queries[0]
        self.assertIn("DOJ LIKE '2026-12-%'", q)
        self.assertIn("DOJ LIKE '%-11-2026%'", q)
        self.assertNotIn("Date_of_Birth", q)

    def test_once_a_day_next_lesson_max_ten_and_stop(self):
        db = FakeDB({"Employee_Master": JOINERS[:1]})
        with env(LESSONS_NEW_JOINERS="1"), patch_all(db) as sent, \
                mock.patch.object(pc_desk, "_holidays", lambda: frozenset()):
            self.assertEqual(m.nj_run(NOW), 1)
            self.assertEqual(m.nj_run(NOW), 0)                     # same day: no second lesson
            self.assertEqual(m.nj_run(NOW.replace(day=12)), 1)
            self.assertIn("lesson 2 of 10", sent["wa"][-1][1])
            self.assertIn("Pending Dashboard", sent["wa"][-1][1])
            for d in range(13, 31):
                m.nj_run(NOW.replace(day=d))
            self.assertEqual(len(sent["wa"]), 10)                  # max 10, then nothing more
            self.assertEqual(sent["store"]["lesson." + TEN]["nj"]["sent"], m.NEW_JOINER_ORDER)
        db2 = FakeDB({"Employee_Master": JOINERS[:1]})
        with env(LESSONS_NEW_JOINERS="1"), patch_all(db2) as sent2, \
                mock.patch.object(pc_desk, "_holidays", lambda: frozenset()):
            m.run(ME, PHONE, "lesson_stop", {}, new_state())
            self.assertEqual(m.nj_run(NOW), 0)
        self.assertEqual(sent2["wa"], [])

    def test_holiday_and_cap(self):
        db = FakeDB({"Employee_Master": JOINERS})
        with env(LESSONS_NEW_JOINERS="1"), patch_all(db) as sent, \
                mock.patch.object(pc_desk, "_holidays", lambda: frozenset({NOW.date()})):
            self.assertEqual(m.nj_run(NOW), 0)
        (n,), sent = self._run(FakeDB({"Employee_Master": JOINERS}), LESSONS_NEW_JOINERS="1", LESSONS_MAX="1")
        self.assertEqual(n, 1)

    def test_parse_doj(self):
        self.assertEqual(str(m.parse_doj("2025-03-25")), "2025-03-25")
        self.assertEqual(str(m.parse_doj("25-03-2025")), "2025-03-25")
        self.assertEqual(str(m.parse_doj("25/03/2025")), "2025-03-25")
        self.assertEqual(str(m.parse_doj("2025-03-25 00:00:00")), "2025-03-25")
        self.assertIsNone(m.parse_doj(""))
        self.assertIsNone(m.parse_doj("N/A"))


if __name__ == "__main__":
    unittest.main()
