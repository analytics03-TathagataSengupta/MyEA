import os
import unittest
from datetime import datetime
from unittest import mock

import actions
import features
import features.daily_checklist as dc
import features.my_day as m
import tasks
from features import pc_desk, sign_desk
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919876543210"
TEN = "9876543210"
ME = scope("AR000143", "Ritu Das")
NOW = datetime(2026, 12, 11, 9, 15)          # a Friday
PEOPLE = [{"Emp_Code": "AR000143", "name": "RITU DAS", "wa": "9876543210"}]


def env(**kw):
    base = {"MY_DAY": "", "MY_DAY_CODES": "", "MY_DAY_AUDIENCE": "all", "MY_DAY_MAX": "",
            "CHECKLIST_NUDGE": ""}
    base.update(kw)
    return mock.patch.dict(os.environ, base)


def t(src, id_, task, planned, done=False, **kw):
    return dict({"source": src, "id": id_, "emp": "AR000143", "task": task, "planned": planned,
                 "done": done, "late": False}, **kw)


CHECK = [t("Checklist", 11, "Site photos", datetime(2026, 12, 11, 18, 0)),
         t("Checklist", 12, "Labour count", datetime(2026, 12, 11, 11, 0)),
         t("Checklist", 13, "Already done", datetime(2026, 12, 11, 10, 0), done=True)]
DELEG = [t("Delegation", "DEL-1", "Vendor follow-up", datetime(2026, 12, 9, 18, 0)),
         t("Delegation", "DEL-2", "Old row", datetime(2026, 12, 11, 12, 0), shifted=True)]
TICK = [t("Ticket", 55, "Printer", datetime(2026, 12, 11, 16, 0))]
FMS = [{"source_db": "fms_purchase", "task_id": "77", "task_name": "PO approval", "fms_name": "Purchase",
        "planned_end_time": "2026-12-11 15:00:00", "doer_code": "AR000143"},
       {"source_db": "fms_purchase", "task_id": "78", "task_name": "Later step", "fms_name": "Purchase",
        "planned_end_time": "2026-12-14 15:00:00", "doer_code": "AR000143"},
       {"source_db": "fms_purchase", "task_id": "79", "task_name": "Someone else", "fms_name": "Purchase",
        "planned_end_time": "2026-12-11 15:00:00", "doer_code": "AR000999"}]
SIGN = [{"id": "AS-20261209-E6LV", "subject": "Bill approval", "status": "director", "director_code": "AR000143",
         "sender_code": "AR000200"}]


class Sources:
    def setUp(self):
        self.p = [mock.patch.object(tasks, "_checklist", lambda c, a, b: list(CHECK)),
                  mock.patch.object(tasks, "_delegation", lambda c, a, b, o: list(DELEG)),
                  mock.patch.object(tasks, "_tickets", lambda c, a, b, o: list(TICK)),
                  mock.patch.object(pc_desk, "_fetch_fms", lambda: (list(FMS), [])),
                  mock.patch.object(pc_desk, "_holidays", lambda: frozenset()),
                  mock.patch.object(sign_desk, "open_requests", lambda: list(SIGN)),
                  mock.patch.object(sign_desk, "_codes_of", lambda c: {str(c or "").upper()}),
                  mock.patch.object(sign_desk, "_eas_of", lambda c: [])]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()


def capture():
    calls = []
    return calls, mock.patch("whatsapp.send_text",
                             lambda to, text, key="", **k: calls.append((to, text, key, k.get("priority"))))


class JobTest(Sources, unittest.TestCase):
    def test_registered(self):
        with patch_all(FakeDB()):
            names = [x["name"] for x in features.tools_for(ME)]
        self.assertEqual(names.count("my_day_reply"), 1)
        self.assertIn("my_day", [j.name for j in features.jobs()])

    def test_off_by_default(self):
        with env():
            self.assertFalse(m.when(NOW))
            db = FakeDB({"Employee_Master": PEOPLE})
            with patch_all(db) as sent:
                self.assertEqual(m.run_job(NOW), 0)
            self.assertEqual(sent["wa"], [])
            self.assertEqual(db.queries, [])

    def test_window(self):
        with env(MY_DAY="1"):
            self.assertTrue(m.when(NOW))
            self.assertTrue(m.when(NOW.replace(hour=10, minute=14)))
            self.assertFalse(m.when(NOW.replace(hour=9, minute=14)))
            self.assertFalse(m.when(NOW.replace(hour=10, minute=15)))
            self.assertFalse(m.when(datetime(2026, 12, 13, 9, 30)))           # Sunday

    def test_one_sorted_numbered_message(self):
        calls, p = capture()
        with env(MY_DAY="1", MY_DAY_CODES="AR000143"), patch_all(FakeDB({"Employee_Master": PEOPLE})) as sent, p:
            self.assertEqual(m.run_job(NOW), 1)
            self.assertEqual(m.run_job(NOW), 0)                                # once a day
        self.assertEqual(len(calls), 1)
        to, text, key, prio = calls[0]
        self.assertEqual((to, key, prio), (PHONE, "ea-myday-20261211-" + TEN, "normal"))
        lines = [ln for ln in text.splitlines() if ln[:2] in ("1.", "2.", "3.", "4.", "5.", "6.", "7.")]
        self.assertEqual(lines, ["1. ⚠ 09 Dec Vendor follow-up (Delegation)",
                                 "2. 11:00 Labour count (Checklist)",
                                 "3. 15:00 PO approval (FMS Purchase)",
                                 "4. 16:00 Printer (Ticket ST-55)",
                                 "5. 18:00 Site photos (Checklist)",
                                 "6. Bill approval (Sign Desk: to sign)"])
        self.assertIn("Good morning Ritu", text)
        self.assertIn("1 overdue", text)
        self.assertIn("done 1 3", text)
        saved = sent["store"]["myday." + TEN]
        self.assertEqual([(i["n"], i["kind"], i["id"]) for i in saved["items"]][:3],
                         [(1, "delegation", "DEL-1"), (2, "checklist", "12"), (3, "fms", "77")])
        self.assertEqual(saved["items"][2]["db"], "fms_purchase")
        nudge = sent["store"]["nudge.checklist." + TEN]                       # replaces the 09:30 nudge
        self.assertEqual((nudge["by"], sorted(nudge["ids"])), ("my_day", ["11", "12"]))

    def test_users_audience(self):
        calls, p = capture()
        with env(MY_DAY="1", MY_DAY_AUDIENCE="users"), patch_all(FakeDB({"Employee_Master": PEOPLE})), p, \
                mock.patch.object(dc, "_recent_bot_users", lambda days=30: set()):
            self.assertEqual(m.run_job(NOW), 0)
        self.assertEqual(calls, [])

    def test_cap(self):
        calls, p = capture()
        with env(MY_DAY="1", MY_DAY_CODES="AR000143", MY_DAY_MAX="0"), \
                patch_all(FakeDB({"Employee_Master": PEOPLE})), p:
            self.assertEqual(m.run_job(NOW), 1)                                # MAX floors at 1

    def test_checklist_left_out_when_nudge_went_first(self):
        calls, p = capture()
        with env(MY_DAY="1", MY_DAY_CODES="AR000143"), patch_all(FakeDB({"Employee_Master": PEOPLE})) as sent, p:
            sent["store"]["nudge.checklist." + TEN] = {"date": "2026-12-11", "ids": ["11", "12"]}
            m.run_job(NOW)
        text = calls[0][1]
        self.assertNotIn("(Checklist)", text)
        self.assertIn("checklist for today came in its own message", text)
        self.assertNotIn("by", sent["store"]["nudge.checklist." + TEN])     # the nudge's numbering kept

    def test_holiday(self):
        calls, p = capture()
        with env(MY_DAY="1", MY_DAY_CODES="AR000143"), patch_all(FakeDB({"Employee_Master": PEOPLE})), p, \
                mock.patch.object(pc_desk, "_holidays", lambda: frozenset({NOW.date()})):
            self.assertEqual(m.run_job(NOW), 0)


class NudgeHandOverTest(unittest.TestCase):
    def test_nudge_waits_for_my_day(self):
        nine30 = NOW.replace(minute=30)
        with env(MY_DAY="1", CHECKLIST_NUDGE="1"), patch_all(FakeDB()) as sent, \
                mock.patch("store.jobs_off", lambda: set()):
            self.assertFalse(dc.nudge_when(nine30))                     # My Day has not run yet
            sent["store"]["job.my_day"] = "2026-12-11"
            self.assertTrue(dc.nudge_when(nine30))
        with env(MY_DAY="1", CHECKLIST_NUDGE="1"), patch_all(FakeDB()), \
                mock.patch("store.jobs_off", lambda: {"my_day"}):
            self.assertTrue(dc.nudge_when(nine30))                      # My Day switched off
        with env(MY_DAY="", CHECKLIST_NUDGE="1"), patch_all(FakeDB()):
            self.assertTrue(dc.nudge_when(nine30))
        with env(MY_DAY="1", CHECKLIST_NUDGE="1"), patch_all(FakeDB()), \
                mock.patch("store.jobs_off", lambda: set()):
            self.assertTrue(dc.nudge_when(NOW.replace(hour=10, minute=15)))   # My Day's window is over

    def test_nudge_skips_numbers_my_day_reached(self):
        rows = [{"id": 11, "emp": "AR000143", "task_name": "Site photos", "dates": "2026-12-11 18:00:00"}]
        with env(CHECKLIST_NUDGE="1", CHECKLIST_NUDGE_AUDIENCE="all"), \
                patch_all(FakeDB({"checklist_data": rows, "Employee_Master": PEOPLE})) as sent:
            sent["store"]["nudge.checklist." + TEN] = {"date": "2026-12-11", "by": "my_day", "ids": ["11"]}
            self.assertEqual(dc.nudge_run(NOW.replace(minute=30)), 0)
        self.assertEqual(sent["wa"], [])


ITEMS = [{"n": 1, "kind": "checklist", "id": "11", "db": None, "task": "Site photos", "label": "Checklist"},
         {"n": 2, "kind": "delegation", "id": "DEL-1", "db": None, "task": "Vendor", "label": "Delegation"},
         {"n": 3, "kind": "checklist", "id": "12", "db": None, "task": "Labour", "label": "Checklist"},
         {"n": 4, "kind": "ticket", "id": "55", "db": None, "task": "Printer", "label": "Ticket ST-55"},
         {"n": 5, "kind": "fms", "id": "77", "db": "fms_purchase", "task": "PO", "label": "FMS Purchase"},
         {"n": 6, "kind": "sign", "id": "AS-20261209-E6LV", "db": None, "task": "Bill", "label": "Sign Desk"},
         {"n": 7, "kind": "fms", "id": "9", "db": "mom", "task": "Minutes", "label": "MOM"}]


class ReplyTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        rec = lambda name: (lambda *a, **k: self.calls.append((name, a[2:], k)) or {"staged": name})  # noqa: E731
        self.p = [mock.patch.object(actions, n, rec(n)) for n in
                  ("prepare_checklist_done", "prepare_delegation_update", "prepare_ticket_update",
                   "prepare_fms_submit", "prepare_mom_update")]
        self.p.append(mock.patch.object(tasks, "now", lambda: NOW))
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()

    def _run(self, args):
        with patch_all(FakeDB()) as sent:
            sent["store"]["myday." + TEN] = {"date": "2026-12-11", "items": ITEMS}
            sent["store"]["nudge.checklist." + TEN] = {"date": "2026-12-11", "by": "my_day", "ids": ["11", "12"]}
            return m.run(ME, PHONE, "my_day_reply", args, new_state())

    def test_checklist_batched_first_rest_returned(self):
        out = self._run({"numbers": [2, 1, 3]})
        self.assertEqual(out["staged"], "prepare_checklist_done")
        self.assertEqual(self.calls[0][1], (["11", "12"],))
        self.assertEqual(out["still_to_do"]["numbers"], [2])
        self.assertEqual(len(self.calls), 1)                         # only one change waits for YES

    def test_delegation_more_time(self):
        out = self._run({"numbers": [2], "action": "more_time", "new_date": "2026-12-15", "remarks": "vendor late"})
        self.assertEqual(out["staged"], "prepare_delegation_update")
        self.assertEqual(self.calls[0][1], ("DEL-1", "Revision", "vendor late", "2026-12-15"))

    def test_ticket_more_time_needs_a_date(self):
        out = self._run({"numbers": [4], "action": "more_time"})
        self.assertTrue(out["nothing_staged"])
        self.assertIn("new completion date", out["skipped"][0]["why"])
        out = self._run({"numbers": [4]})
        self.assertEqual(self.calls[-1][1], ("55", "Complete", "", ""))

    def test_fms_and_mom(self):
        self._run({"numbers": [5], "decision": "Approve"})
        self.assertEqual(self.calls[-1][0], "prepare_fms_submit")
        self.assertEqual(self.calls[-1][1][:3], ("fms_purchase", "77", "Approve"))
        self._run({"numbers": [7]})
        self.assertEqual(self.calls[-1][:2], ("prepare_mom_update", (["9"], "done", "")))
        out = self._run({"numbers": [5], "action": "more_time", "new_date": "2026-12-15"})
        self.assertTrue(out["nothing_staged"])

    def test_checklist_more_time_refused_and_sign_desk_pointer(self):
        out = self._run({"numbers": [1, 6], "action": "more_time"})
        self.assertTrue(out["nothing_staged"])
        self.assertEqual(out["sign_desk"][0]["ref"], "AS-20261209-E6LV")
        self.assertIn("prepare_signdesk_sign_link", out["sign_desk_how"])

    def test_bad_number(self):
        with self.assertRaises(tasks.ScopeError):
            self._run({"numbers": [9]})

    def test_nudge_tool_numbers_follow_my_day(self):
        with patch_all(FakeDB()) as sent:
            sent["store"]["myday." + TEN] = {"date": "2026-12-11", "items": ITEMS}
            sent["store"]["nudge.checklist." + TEN] = {"date": "2026-12-11", "by": "my_day", "ids": ["11", "12"]}
            out = dc.nudge_done(ME, PHONE, numbers=[2])
        self.assertEqual(out["staged"], "prepare_delegation_update")

    def test_no_my_day_today_falls_back_to_nudge(self):
        with patch_all(FakeDB({"checklist_data": [{"id": 12, "emp": "AR000143", "task_name": "x",
                                                   "actual_date": None}]})) as sent:
            sent["store"]["nudge.checklist." + TEN] = {"date": "2026-12-11", "ids": ["11", "12"]}
            out = m.reply(ME, PHONE, [2])
        self.assertEqual(self.calls[0][1], (["12"],))
        self.assertEqual(out["staged"], "prepare_checklist_done")
        with patch_all(FakeDB()):
            out = m.reply(ME, PHONE, [2])
        self.assertIsNone(out["my_day_list"])


class FetchSplitTest(unittest.TestCase):
    def test_splits_when_cut(self):
        seen = []

        def fn(codes):
            seen.append(len(codes))
            return [{"emp": c} for c in codes for _ in range(150)][:tasks.MAX_TASK_ROWS]
        rows = tasks.fetch_split(fn, ["AR00000%d" % i for i in range(1, 5)])
        self.assertEqual(len(rows), 600)                              # 4 x 150, nothing cut
        self.assertEqual(seen[0], 4)


if __name__ == "__main__":
    unittest.main()
