import os
import unittest
from datetime import datetime
from unittest import mock

import features
import features.daily_checklist as dc
import tasks
from features import em_weekly, quality
from tests.fake import FakeDB, patch_all

NOW = datetime(2026, 12, 16, 17, 0)          # Wednesday


def t(emp, done, planned, late=False, task="x", src="Checklist"):
    return {"emp": emp, "done": done, "late": late, "planned": planned, "task": task, "source": src}


def env(**kw):
    base = {"EM_MIDWEEK": "", "EM_MIDWEEK_CODES": "", "EM_MIDWEEK_AUDIENCE": "all", "EM_MIDWEEK_MAX": ""}
    base.update(kw)
    return mock.patch.dict(os.environ, base)


def checklist(codes, a, b):
    if a == NOW.date():                       # the "still due" read: today to Sunday
        return [t("AR000100", False, datetime(2026, 12, 16, 12, 0)),          # already past: not "still due"
                t("AR000100", False, datetime(2026, 12, 18, 11, 0), task="Site photos"),
                t("AR000100", True, datetime(2026, 12, 19, 11, 0))]
    return [t("AR000100", True, datetime(2026, 12, 14, 10, 0)), t("AR000100", False, datetime(2026, 12, 15, 10, 0)),
            t("AR000100", True, datetime(2026, 12, 15, 11, 0), late=True),
            t("AR000100", True, datetime(2026, 12, 16, 9, 0))]


def db():
    return FakeDB({
        "em_report_score": [], "em_report_commitments": [],
        "e.STATUS = 'ACTIVE'": [{"c": "AR000100", "n": "Ritu Das", "hod": ""},
                                {"c": "AR000200", "n": "Idle Person", "hod": "AR000100"}],
        "TRIM(Whatsapp)": [{"Emp_Code": "AR000100", "name": "Ritu Das", "wa": "9876543210"},
                           {"Emp_Code": "AR000200", "name": "Idle Person", "wa": "9830000000"}],
    })


class MidweekTest(unittest.TestCase):
    def setUp(self):
        self.p = [mock.patch.object(tasks, "now", lambda: NOW),
                  mock.patch.object(tasks, "_checklist", checklist),
                  mock.patch.object(tasks, "_delegation",
                                    lambda c, a, b, o: [t("AR000100", False, datetime(2026, 12, 19, 18, 0),
                                                          task="Vendor follow-up", src="Delegation")]
                                    if a == NOW.date() else []),
                  mock.patch.object(tasks, "_tickets", lambda c, a, b, o: []),
                  mock.patch.object(quality, "cumulative_lookup", lambda a, b, s: ({}, []))]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()

    def test_registered_and_off_by_default(self):
        self.assertIn("em_midweek_wa", [j.name for j in features.jobs()])
        with env():
            self.assertFalse(em_weekly.midweek_when(NOW))
            with patch_all(db()) as sent:
                self.assertEqual(em_weekly.midweek_run(NOW), 0)
            self.assertEqual(sent["wa"], [])

    def test_when(self):
        with env(EM_MIDWEEK="1"):
            self.assertTrue(em_weekly.midweek_when(NOW))
            self.assertTrue(em_weekly.midweek_when(NOW.replace(minute=59)))
            self.assertFalse(em_weekly.midweek_when(NOW.replace(hour=18)))
            self.assertFalse(em_weekly.midweek_when(datetime(2026, 12, 17, 17, 0)))    # Thursday

    def test_one_message_per_person_with_figures(self):
        calls = []
        with env(EM_MIDWEEK="1"), patch_all(db()) as sent, \
                mock.patch("whatsapp.send_text", lambda to, text, key="", **k: calls.append((to, text, key, k))):
            self.assertEqual(em_weekly.midweek_run(NOW), 1)          # the idle person gets nothing
            self.assertEqual(em_weekly.midweek_run(NOW), 0)          # once a day
        self.assertEqual(len(calls), 1)
        to, text, key, k = calls[0]
        self.assertEqual((to, key, k.get("priority")), ("919876543210", "ea-emmid-20261216-9876543210", "normal"))
        self.assertIn("Hi Ritu, your EM score so far this week", text)
        self.assertIn("*-25.00%* (WND) / *-33.33%* on-time", text)   # 1 of 4 pending, 1 of 3 done late
        self.assertIn("Done 3 of 4", text)
        self.assertIn("2 task(s) still due before Sunday", text)
        self.assertIn("• Fri 11:00 Site photos (Checklist)", text)
        self.assertIn("• Sat 18:00 Vendor follow-up (Delegation)", text)
        self.assertIn("approximation", text)
        self.assertEqual(sent["store"]["emmid.9876543210"]["date"], "2026-12-16")

    def test_audience_and_allow_list(self):
        calls = []
        cap = mock.patch("whatsapp.send_text", lambda to, text, key="", **k: calls.append(to))
        with env(EM_MIDWEEK="1", EM_MIDWEEK_AUDIENCE="users"), patch_all(db()), cap, \
                mock.patch.object(dc, "_recent_bot_users", lambda days=30: {"AR000200"}):
            self.assertEqual(em_weekly.midweek_run(NOW), 0)
        with env(EM_MIDWEEK="1", EM_MIDWEEK_CODES="AR000200"), patch_all(db()), cap:
            self.assertEqual(em_weekly.midweek_run(NOW), 0)
        self.assertEqual(calls, [])

    def test_minus_score_shown(self):
        r = {"total_task": 4, "done": 3, "pending": 1, "delayed": 1, "wnd_pct": -0.05, "wnd_ontime_pct": -0.05,
             "minus_score": -5}
        text = em_weekly.midweek_text("Ritu", r, [], 51, NOW.date(), NOW.date())
        self.assertIn("(-)Score entered", text)
        self.assertIn("Nothing else is due before Sunday", text)


if __name__ == "__main__":
    unittest.main()
