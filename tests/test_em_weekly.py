import os
import unittest
from datetime import date, datetime
from unittest import mock

import features
import tasks
from features import em_weekly, quality
from tests.fake import FakeDB, new_state, patch_all, scope

NOW = datetime(2026, 12, 12, 18, 30)     # Saturday


def t(emp, done, late=False):
    return {"emp": emp, "done": done, "late": late}


class Base(unittest.TestCase):
    def setUp(self):
        self.p = [mock.patch.object(tasks, "now", lambda: NOW),
                  mock.patch.object(tasks, "_checklist", lambda c, a, b: [t("AR000100", True), t("AR000100", False),
                                                                         t("AR000200", True, True)]),
                  mock.patch.object(tasks, "_delegation", lambda c, a, b, o: [t("AR000200", True)]),
                  mock.patch.object(tasks, "_tickets", lambda c, a, b, o: []),
                  mock.patch.object(quality, "cumulative_lookup",
                                    lambda a, b, s: ({"AR000100": {"total": 4, "returns": 1, "score": -25.0}}, []))]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()


def db():
    return FakeDB({
        "em_report_score": [{"emp_code": "AR000200", "week_num": "Week - 37", "score": -5}],
        "em_report_commitments": [{"emp_code": "AR000100", "commitment_score": "0%"}],
        "e.STATUS = 'ACTIVE'": [{"c": "AR000100", "n": "Hod", "hod": ""}, {"c": "AR000200", "n": "Member", "hod": "AR000100"},
                                {"c": "AR000300", "n": "Other", "hod": "AR000999"}],
        "Person_Accountable AS name": [{"Emp_Code": "AR000100", "name": "Hod"}, {"Emp_Code": "AR000200", "name": "Member"}],
    })


class Rows(Base):
    def test_figures(self):
        with patch_all(db()):
            d = em_weekly.em_rows(["AR000100", "AR000200"], date(2026, 12, 7), date(2026, 12, 13))
        self.assertEqual(d["week_num"], 37)
        a, b = d["rows"]["AR000100"], d["rows"]["AR000200"]
        self.assertEqual((a["total_task"], a["done"], a["pending"], a["delayed"]), (2, 1, 1, 0))
        self.assertEqual(a["wnd_pct"], -0.5)
        self.assertEqual(a["wnd_ontime_pct"], 0.0)
        self.assertEqual(a["q_label"], "Task 04 | Return 01 | QWND -25.00%")
        self.assertEqual(a["commitment"], "0%")
        self.assertEqual(b["wnd_pct"], -0.05)                         # (-)Score replaces both
        self.assertEqual(b["wnd_ontime_pct"], -0.05)

    def test_hod_summary_and_scope(self):
        with patch_all(db()):
            out = em_weekly.run(scope("AR000100", codes=["AR000100", "AR000200"], is_hod=True), "91",
                                "em_weekly_summary", {}, new_state())
        self.assertEqual([p["emp_code"] if "emp_code" in p else p["name"] for p in out["people"]], ["Hod", "Member"])
        self.assertIn("reply for any discrepancies", out["text"])
        self.assertIn("bot's count", out["text"])
        with patch_all(db()):
            with self.assertRaises(tasks.ScopeError):
                em_weekly.run(scope("AR000100"), "91", "em_weekly_summary", {"who": "AR000300"}, new_state())

    def test_non_hod_gets_self(self):
        with patch_all(db()):
            out = em_weekly.summary(scope("AR000200"))
        self.assertEqual(len(out["people"]), 1)


class Job(Base):
    def test_when_and_key(self):
        with mock.patch.dict(os.environ, {"EM_WEEKLY_WA": ""}):
            self.assertFalse(em_weekly.when(NOW))
        with mock.patch.dict(os.environ, {"EM_WEEKLY_WA": "1"}):
            self.assertTrue(em_weekly.when(NOW))
            self.assertFalse(em_weekly.when(datetime(2026, 12, 11, 18, 30)))
            self.assertFalse(em_weekly.when(datetime(2026, 12, 12, 18, 31)))
        self.assertEqual(em_weekly.key(NOW), "2026-12-07")
        # retired 28-Dec-2026: the portal sends the HODs the EM PDFs on WhatsApp instead of this text
        self.assertNotIn("em_weekly_wa", [j.name for j in features.jobs()])

    def test_run(self):
        with mock.patch.dict(os.environ, {"EM_WEEKLY_WA": ""}), patch_all(db()) as sent:
            self.assertEqual(em_weekly.weekly_run(NOW), [])
        self.assertEqual(sent["wa"], [])
        with mock.patch.dict(os.environ, {"EM_WEEKLY_WA": "1"}), patch_all(db()) as sent:
            out = em_weekly.weekly_run(NOW)
        self.assertEqual(out, [("AR000100", "sent")])                  # only the HOD of an ACTIVE employee
        self.assertEqual(len(sent["wa"]), 1)
        self.assertIn("Member", sent["wa"][0][1])


if __name__ == "__main__":
    unittest.main()
