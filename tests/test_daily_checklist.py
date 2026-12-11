import os
import unittest
from datetime import datetime
from unittest import mock

import actions
import features
import features.daily_checklist as m
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919876543210"
ME = scope("AR000143", "Ritu Das")
NOW = datetime(2026, 12, 11, 9, 30)          # a Friday
ROWS = [{"id": 11, "emp": "AR000143", "task_name": "Site photos", "dates": "2026-12-11 18:00:00"},
        {"id": 12, "emp": "AR000143", "task_name": "Labour count", "dates": "2026-12-11 11:00:00"},
        {"id": 21, "emp": "AR000200", "task_name": "Store report", "dates": "2026-12-11 00:00:00"}]
PEOPLE = [{"Emp_Code": "AR000143", "name": "RITU DAS", "wa": "9876543210"},
          {"Emp_Code": "AR000200", "name": "Amit Sen", "wa": "98300 00000"}]


def env(**kw):
    base = {"CHECKLIST_NUDGE": "", "CHECKLIST_NUDGE_CODES": "", "CHECKLIST_NUDGE_AUDIENCE": "all",
            "CHECKLIST_NUDGE_MAX": ""}
    base.update(kw)
    return mock.patch.dict(os.environ, base)


class NudgeJobTest(unittest.TestCase):
    def test_tool_registered_once(self):
        with patch_all(FakeDB()):
            names = [t["name"] for t in features.tools_for(ME)]
        self.assertEqual(names.count("daily_checklist_nudge_done"), 1)
        self.assertNotIn("daily_checklist_for", names)   # get_tasks range already covers any date
        self.assertIn("checklist_nudge", [j.name for j in features.jobs()])

    def test_off_by_default(self):
        with env():
            self.assertFalse(m.nudge_when(NOW))
            db = FakeDB({"checklist_data": ROWS, "Employee_Master": PEOPLE})
            with patch_all(db) as sent:
                self.assertEqual(m.nudge_run(NOW), 0)
            self.assertEqual(sent["wa"], [])
            self.assertEqual(db.queries, [])

    def test_when_window(self):
        with env(CHECKLIST_NUDGE="1"):
            self.assertTrue(m.nudge_when(NOW))
            self.assertTrue(m.nudge_when(NOW.replace(hour=10, minute=29)))
            self.assertFalse(m.nudge_when(NOW.replace(hour=9, minute=29)))
            self.assertFalse(m.nudge_when(NOW.replace(hour=10, minute=30)))
            self.assertFalse(m.nudge_when(datetime(2026, 12, 13, 9, 45)))     # Sunday

    def test_run_sends_one_numbered_message_each(self):
        with env(CHECKLIST_NUDGE="1"):
            db = FakeDB({"checklist_data": ROWS, "Employee_Master": PEOPLE})
            with patch_all(db) as sent:
                self.assertEqual(m.nudge_run(NOW), 2)
                self.assertEqual(m.nudge_run(NOW), 0)            # never twice a day
        self.assertEqual(len(sent["wa"]), 2)
        to, text = next(x for x in sent["wa"] if x[0] == "919876543210")
        self.assertIn("Good morning Ritu", text)
        self.assertIn("1. Site photos (18:00)", text)
        self.assertIn("2. Labour count (11:00)", text)
        self.assertIn("DONE ALL", text)
        self.assertIn("likho", text)                              # Hinglish / Benglish line
        self.assertEqual(sent["store"]["nudge.checklist.9876543210"]["ids"], ["11", "12"])
        sql = db.queries[0]
        self.assertIn("c.actual_date IS NULL", sql)
        self.assertIn("2026-12-11 00:00:00", sql)

    def test_allow_list_and_audience(self):
        with env(CHECKLIST_NUDGE="1", CHECKLIST_NUDGE_CODES="AR000200"):
            db = FakeDB({"checklist_data": ROWS, "Employee_Master": PEOPLE})
            with patch_all(db) as sent:
                m.nudge_run(NOW)
        self.assertEqual([to for to, _ in sent["wa"]], ["919830000000"])
        with env(CHECKLIST_NUDGE="1", CHECKLIST_NUDGE_AUDIENCE="users"):
            db = FakeDB({"checklist_data": ROWS, "Employee_Master": PEOPLE})
            with patch_all(db) as sent, mock.patch.object(m, "_recent_bot_users", lambda days=30: {"AR000143"}):
                m.nudge_run(NOW)
        self.assertEqual([to for to, _ in sent["wa"]], ["919876543210"])

    def test_cap(self):
        with env(CHECKLIST_NUDGE="1", CHECKLIST_NUDGE_MAX="1"):
            db = FakeDB({"checklist_data": ROWS, "Employee_Master": PEOPLE})
            with patch_all(db) as sent:
                self.assertEqual(m.nudge_run(NOW), 1)
        self.assertEqual(len(sent["wa"]), 1)

    def test_language_and_long_list(self):
        items = [{"id": i, "task_name": f"T{i}", "dates": "2026-12-11 00:00:00"} for i in range(20)]
        bn = m.nudge_text("রিতু দাস", NOW.date(), items, "bn")
        self.assertIn("সুপ্রভাত", bn)
        self.assertIn("15. T14", bn)
        self.assertNotIn("16. ", bn)
        self.assertIn("5", bn.split("15. T14")[1])               # "…আরও 5টি"


class NudgeReplyTest(unittest.TestCase):
    def _store(self, sent, ids):
        sent["store"]["nudge.checklist.9876543210"] = {"date": tasks.now().date().isoformat(), "ids": ids}

    def test_done_all_stages_existing_mark_done(self):
        db = FakeDB({"FROM alcove_checklist.checklist_data WHERE id IN": [
            {"id": 11, "emp": "AR000143", "task_name": "Site photos", "actual_date": None},
            {"id": 12, "emp": "AR000143", "task_name": "Labour count", "actual_date": "2026-12-11 09:00:00"}]})
        with patch_all(db) as sent, mock.patch.object(actions, "prepare_checklist_done",
                                                      lambda s, p, ids: {"staged": ids}) as _:
            self._store(sent, ["11", "12"])
            out = m.run(ME, PHONE, "daily_checklist_nudge_done", {"all": True}, new_state())
        self.assertEqual(out["staged"], ["11"])
        self.assertEqual(out["skipped"][0]["why"], "already done")

    def test_numbers(self):
        db = FakeDB({"checklist_data": [{"id": 12, "emp": "AR000143", "task_name": "x", "actual_date": None}]})
        with patch_all(db) as sent, mock.patch.object(actions, "prepare_checklist_done",
                                                      lambda s, p, ids: {"staged": ids}):
            self._store(sent, ["11", "12"])
            out = m.nudge_done(ME, PHONE, numbers=[2])
            self.assertEqual(out["staged"], ["12"])
            with self.assertRaises(tasks.ScopeError):
                m.nudge_done(ME, PHONE, numbers=[3])

    def test_more_than_50_staged_in_batches(self):
        rows = [{"id": i, "emp": "AR000143", "task_name": "x", "actual_date": None} for i in range(1, 62)]
        with patch_all(FakeDB({"checklist_data": rows})) as sent, \
                mock.patch.object(actions, "prepare_checklist_done", lambda s, p, ids: {"staged": ids}):
            self._store(sent, [str(i) for i in range(1, 62)])
            out = m.nudge_done(ME, PHONE, all_=True)
        self.assertEqual(len(out["staged"]), 50)
        self.assertIn("11 more", out["not_included"])

    def test_not_mine_skipped(self):
        db = FakeDB({"checklist_data": [{"id": 11, "emp": "AR000999", "task_name": "x", "actual_date": None}]})
        with patch_all(db) as sent:
            self._store(sent, ["11"])
            out = m.nudge_done(ME, PHONE, all_=True)
        self.assertTrue(out["nothing_to_mark"])

    def test_no_nudge_today(self):
        with patch_all(FakeDB()) as sent:
            sent["store"]["nudge.checklist.9876543210"] = {"date": "2026-01-01", "ids": ["1"]}
            out = m.nudge_done(ME, PHONE, all_=True)
        self.assertIsNone(out["morning_list"])

    def test_full_flow_through_actions_execute(self):
        """DONE ALL -> staged by actions.prepare_checklist_done -> YES -> actions executor."""
        rows = [{"id": 11, "emp": "AR000143", "task_name": "Site photos", "actual_date": None,
                 "dates": datetime(2026, 12, 11, 18, 0)}]
        db = FakeDB({"checklist_data": rows})
        with patch_all(db) as sent:
            self._store(sent, ["11"])
            out = m.nudge_done(ME, PHONE, all_=True)
            self.assertEqual(out["status"], "awaiting_confirmation")
            self.assertEqual(sent["store"]["pending." + PHONE]["action"], "checklist_done")
            with mock.patch.object(actions, "_now", lambda: datetime(2026, 12, 11, 10, 0)):
                msg = actions.execute(PHONE)
        self.assertIn("1 checklist item(s) marked done", msg)
        self.assertTrue(any("UPDATE alcove_checklist.checklist_data" in w[0] for w in db.writes))


if __name__ == "__main__":
    unittest.main()
