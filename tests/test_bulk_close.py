import unittest
from datetime import datetime
from unittest import mock

import actions
import features.bulk_close as m
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919876543210"
ME = scope("AR000143", "Ritu Das")
BOSS = scope("AR000623", "Admin", all_access=True)


def staged(sent):
    return sent["store"]["pending." + PHONE]


class PrepareTest(unittest.TestCase):
    def test_checklist_all_today_selects_own_open(self):
        db = FakeDB({"checklist_data": [
            {"id": 11, "emp": "AR000143", "task": "Site photos", "due": "2026-12-11 18:00:00", "actual_date": None},
            {"id": 12, "emp": "AR000143", "task": "Labour", "due": "2026-12-11 11:00:00", "actual_date": None}]})
        with patch_all(db) as sent:
            out = m.run(ME, PHONE, "daily_prepare_bulk_close", {"kind": "checklist", "select": "all_today"},
                        new_state())
        self.assertEqual(out["will_close"], 2)
        p = staged(sent)
        self.assertEqual(p["action"], "feat:bulk_close:close")
        self.assertEqual(p["params"], {"kind": "checklist", "ids": ["11", "12"], "remarks": ""})
        sql = db.queries[0]
        self.assertIn("UPPER(TRIM(c.EMP_ID)) = 'AR000143'", sql)
        self.assertIn("c.actual_date IS NULL", sql)
        self.assertNotIn("REPLACE(", sql)

    def test_ids_mixed_lists_skips(self):
        db = FakeDB({"support_tickets": [
            {"id": 5, "emp": "AR000143", "raiser": "AR000999", "task": "Fix pump", "status": "Pending"},
            {"id": 6, "emp": "AR000777", "raiser": "AR000999", "task": "Other's", "status": "Pending"},
            {"id": 7, "emp": "AR000143", "raiser": "AR000999", "task": "Done one", "status": "Complete"}]})
        with patch_all(db) as sent:
            out = m.prepare(ME, PHONE, "ticket", ids=["ST-5", "6", "st7", "8"])
        self.assertEqual(out["will_close"], 1)
        self.assertEqual(out["skipped"], 3)
        s = staged(sent)["summary"]
        self.assertIn("ST-5: Fix pump", s)
        self.assertIn("ST-6 Other's: not yours", s)
        self.assertIn("ST-7 Done one: already Complete", s)
        self.assertIn("ST-8: not found", s)

    def test_raiser_may_close_ticket(self):
        db = FakeDB({"support_tickets": [{"id": 5, "emp": "AR000777", "raiser": "AR000143", "task": "x",
                                          "status": "Revision"}]})
        with patch_all(db):
            self.assertEqual(m.prepare(ME, PHONE, "ticket", ids=["5"])["will_close"], 1)

    def test_nothing_allowed_is_refused(self):
        db = FakeDB({"delegation_tasks": [{"id": "T1", "row_id": 9, "emp": "AR000777", "task": "x",
                                           "status": "Pending"}]})
        with patch_all(db), self.assertRaises(tasks.ScopeError):
            m.prepare(ME, PHONE, "delegation", ids=["T1"])

    def test_full_access_any(self):
        db = FakeDB({"delegation_tasks": [{"id": "T1", "row_id": 9, "emp": "AR000777", "task": "x",
                                           "status": "Pending"}]})
        with patch_all(db):
            self.assertEqual(m.prepare(BOSS, PHONE, "delegation", ids=["T1"])["will_close"], 1)

    def test_empty_selection(self):
        with patch_all(FakeDB()):
            out = m.prepare(ME, PHONE, "delegation", select="all_overdue")
        self.assertTrue(out["nothing_to_close"])

    def test_bad_ids(self):
        with patch_all(FakeDB()):
            for kind, ids in (("checklist", ["1; DROP"]), ("delegation", ["T1'"]), ("ticket", ["abc"])):
                with self.assertRaises(tasks.ScopeError):
                    m.prepare(ME, PHONE, kind, ids=ids)
            with self.assertRaises(tasks.ScopeError):
                m.prepare(ME, PHONE, "checklist", ids=[str(i) for i in range(60)])


class ExecuteTest(unittest.TestCase):
    def test_each_item_rechecked_and_closed_by_existing_executor(self):
        verdicts = {"T1": (None, {"id": 101}), "T2": ("not yours (only its doer can close it)", None),
                    "T3": (None, {"id": 103})}
        calls = []

        def exec_upd(p, actor):
            calls.append((p, actor))
            if p["task_id"] == "T3":
                import writes
                raise writes.WriteError("Delegation T3 is already Complete.")
            return "ok"
        with patch_all(FakeDB()), \
                mock.patch.object(m, "_recheck", lambda k, i, a, f: verdicts[i]), \
                mock.patch.object(actions, "_exec_delegation_update", exec_upd):
            msg = m._close({"kind": "delegation", "ids": ["T1", "T2", "T3"], "remarks": "done on site"},
                           "AR000143", PHONE)
        self.assertTrue(msg.startswith("1 of 3 done, 2 refused."))
        self.assertIn("✅ T1: completed", msg)
        self.assertIn("❌ T2: not yours", msg)
        self.assertIn("❌ T3: Delegation T3 is already Complete.", msg)
        self.assertEqual(calls[0][0], {"row": 101, "task_id": "T1", "action": "Complete", "remarks": "done on site"})

    def test_checklist_through_yes(self):
        db = FakeDB({"checklist_data": [{"id": 11, "emp": "AR000143", "task": "a", "due": None,
                                         "actual_date": None, "dates": datetime(2026, 12, 11, 18, 0)}]})
        with patch_all(db) as sent, mock.patch.object(actions, "_now", lambda: datetime(2026, 12, 11, 10, 0)):
            m.prepare(ME, PHONE, "checklist", ids=["11"])
            msg = actions.execute(PHONE)
        self.assertTrue(msg.startswith("1 of 1 done"), msg)
        self.assertIn("✅ #11: done", msg)
        sqls = [w[0] for w in db.writes]
        self.assertTrue(any("FOR UPDATE" in s for s in sqls))
        self.assertTrue(any(s.startswith("UPDATE alcove_checklist.checklist_data") for s in sqls))

    def test_recheck_refuses_other_doer_at_execute(self):
        db = FakeDB({"checklist_data": [{"id": 11, "emp": "AR000777", "actual_date": None}]})
        with patch_all(db):
            msg = m._close({"kind": "checklist", "ids": ["11"]}, "AR000143", PHONE)
        self.assertIn("❌ #11: not yours", msg)
        self.assertFalse(any(w[0].startswith("UPDATE") for w in db.writes))

    def test_ticket_close_uses_existing_executor(self):
        db = FakeDB({"support_tickets": [{"id": 5, "status": "Pending", "raiser": "AR000999", "emp": "AR000143",
                                          "solver": "AR000143", "task_name": "Fix pump"}]})
        with patch_all(db) as sent:
            msg = m._close({"kind": "ticket", "ids": ["5"], "remarks": ""}, "AR000143", PHONE)
        self.assertIn("✅ ST-5: closed", msg)
        self.assertTrue(any("UPDATE alcovedb_2024.support_tickets SET status" in w[0] for w in db.writes))
        self.assertEqual(len(sent["wa"]), 1)            # the executor's usual note to the raiser


if __name__ == "__main__":
    unittest.main()
