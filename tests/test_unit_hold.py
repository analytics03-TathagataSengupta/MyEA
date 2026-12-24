import os
import unittest
from datetime import datetime
from unittest import mock

import features
from features import unit_hold as uh
from tests.fake import FakeDB, new_state, patch_all, scope

EDITOR = "AR002072"       # SB_MENU_ALLOWED
VIEWER = "AR001275"       # SB_VIEW_ONLY
NOBODY = "AR000143"


def names(sc):
    return {t["name"] for t in features.tools_for(sc)}


class Access(unittest.TestCase):
    def test_ordinary_employee_gets_no_hold_tools(self):
        self.assertFalse({n for n in names(scope(NOBODY)) if "unit_hold" in n})

    def test_full_access_reads_but_does_not_change(self):
        self.assertEqual({n for n in names(scope("AR000979", all_access=True)) if "unit_hold" in n},
                         {"unit_hold_list"})               # owner, 24-Dec-2026

    def test_viewer_lists_only(self):
        self.assertEqual({n for n in names(scope(VIEWER)) if "unit_hold" in n}, {"unit_hold_list"})

    def test_editor_gets_all(self):
        self.assertEqual({n for n in names(scope(EDITOR)) if "unit_hold" in n},
                         {"unit_hold_list", "prepare_unit_hold_create", "prepare_unit_hold_release",
                          "prepare_unit_hold_extend"})

    def test_viewer_cannot_see_triveni(self):
        with patch_all(FakeDB()):
            with self.assertRaises(__import__("tasks").ScopeError):
                uh.run(scope(VIEWER), "91", "unit_hold_list", {"project": "triveni"}, new_state())

    def test_run_tool_rechecks_rule(self):
        import tasks
        with patch_all(FakeDB()):
            with self.assertRaises(tasks.ScopeError):
                features.run_tool(scope(NOBODY), "91", "unit_hold_list", {}, new_state())


HOLD = {"id": 7, "flat_id": "T5 8K", "tower": "TOWER 5", "date_of_hold": "2026-12-08",
        "status": "Unit on Hold-NK", "hold_by": "NK", "customer_name": "Zed Buyer", "created_by": EDITOR,
        "is_active": 1}


class Reads(unittest.TestCase):
    def test_list_shape_and_filter(self):
        db = FakeDB({"FROM alcove_sales.unit_hold ": [HOLD]})
        with patch_all(db):
            out = uh.run(scope(EDITOR), "91", "unit_hold_list", {"flat": "t5-8k", "mine": True}, new_state())
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["active_by_status"], {"Unit on Hold-NK": 1})
        self.assertEqual(out["holds"][0]["flat_id"], "T5 8K")
        sql = db.queries[-1]
        self.assertIn("is_active = 1", sql)
        self.assertIn("flat_id = 'T5 8K'", sql)
        self.assertIn(f"IN ('{EDITOR}')", sql)

    def test_viewer_lists_sangam(self):
        db = FakeDB({"FROM alcove_sales.unit_hold ": [HOLD]})
        with patch_all(db):
            out = uh.run(scope(VIEWER), "91", "unit_hold_list", {}, new_state())
        self.assertEqual(out["count"], 1)


class Writes(unittest.TestCase):
    def test_create_propose_then_action(self):
        db = FakeDB({"raw_sheet": [{"status": "Unsold"}]})
        with patch_all(db) as sent:
            out = uh.run(scope(EDITOR), "91", "prepare_unit_hold_create",
                         {"flat": "T5 8K", "status": "Unit on Hold-NK", "hold_by": "NK"}, new_state())
            self.assertEqual(out["status"], "awaiting_confirmation")
            pend = sent["store"]["pending.91"]
            self.assertEqual(pend["action"], "feat:unit_hold:create")
            self.assertEqual(pend["params"]["tower"], "TOWER 5")
            msg = features.execute(pend["action"], pend["params"], pend["actor"], "91")
        self.assertIn("now on hold", msg)
        sqls = [s for s, _ in db.writes]
        self.assertTrue(sqls[0].startswith("SELECT id FROM alcove_sales.unit_hold WHERE flat_id"))
        self.assertIn("FOR UPDATE", sqls[0])
        self.assertTrue(sqls[1].startswith("INSERT INTO alcove_sales.unit_hold ("))
        self.assertEqual(db.writes[1][1][-1], EDITOR)       # created_by

    def test_create_refused_when_already_held(self):
        import tasks
        db = FakeDB({"raw_sheet": [{"status": "Unsold"}], "from alcove_sales.unit_hold where flat_id": [{"id": 1}]})
        with patch_all(db):
            with self.assertRaises(tasks.ScopeError):
                uh.run(scope(EDITOR), "91", "prepare_unit_hold_create",
                       {"flat": "T5 8K", "status": "Unit on Hold-NK"}, new_state())

    def test_create_action_rechecks_hold_inside_tx(self):
        import writes
        db = FakeDB({"FOR UPDATE": [{"id": 3}]})
        p = {"project": "sangam", "flat_id": "T5 8K", "status": "Unit on Hold-NK"}
        with patch_all(db):
            with self.assertRaises(writes.WriteError):
                uh._do_create(p, EDITOR, "91")
        self.assertFalse([s for s, _ in db.writes if s.startswith("INSERT")])

    def test_action_rechecks_permission(self):
        import writes
        db = FakeDB()
        with patch_all(db):
            for fn in (uh._do_create, uh._do_release, uh._do_extend):
                with self.assertRaises(writes.WriteError):
                    fn({"project": "sangam", "id": 7, "flat_id": "T5 8K", "rehold_date": "2026-12-11"},
                       VIEWER, "91")
        self.assertEqual(db.writes, [])

    def test_create_refuses_unknown_flat_and_warns_sold(self):
        import tasks
        with patch_all(FakeDB()):
            with self.assertRaises(tasks.ScopeError):
                uh.run(scope(EDITOR), "91", "prepare_unit_hold_create",
                       {"flat": "T5 8K", "status": "Unit on Hold-NK"}, new_state())
        with patch_all(FakeDB({"raw_sheet": [{"status": "Sold"}]})):
            out = uh.run(scope(EDITOR), "91", "prepare_unit_hold_create",
                         {"flat": "T5 8K", "status": "Booking On Hold"}, new_state())
        self.assertIn("Sold", out["summary"])

    def test_bad_inputs(self):
        import tasks
        with patch_all(FakeDB({"raw_sheet": [{"status": "Unsold"}]})):
            for a in ({"flat": "Tower five", "status": "Unit on Hold-NK"},
                      {"flat": "T5 8K", "status": "Reserved"},
                      {"flat": "T5 8K", "status": "Unit on Hold-NK", "date_of_hold": "11/12/2026"}):
                with self.assertRaises(tasks.ScopeError):
                    uh.run(scope(EDITOR), "91", "prepare_unit_hold_create", a, new_state())

    def test_viewer_cannot_prepare(self):
        import tasks
        with patch_all(FakeDB()):
            with self.assertRaises(tasks.ScopeError):
                uh.run(scope(VIEWER), "91", "prepare_unit_hold_release", {"flat": "T5 8K"}, new_state())

    def test_release_and_extend(self):
        db = FakeDB({"FROM alcove_sales.unit_hold ": [HOLD]})
        with patch_all(db) as sent:
            uh.run(scope(EDITOR), "91", "prepare_unit_hold_release", {"flat": "T5 8K"}, new_state())
            pend = sent["store"]["pending.91"]
            self.assertEqual(pend["params"]["id"], 7)
            features.execute(pend["action"], pend["params"], pend["actor"], "91")
            uh.run(scope(EDITOR), "91", "prepare_unit_hold_extend",
                   {"hold_id": 7, "rehold_date": "2026-12-12"}, new_state())
            pend = sent["store"]["pending.91"]
            features.execute(pend["action"], pend["params"], pend["actor"], "91")
        rel, ext = db.writes[0], db.writes[1]
        self.assertIn("SET `is_active`=0, `released_by`=%s, `released_at`=NOW()", rel[0])
        self.assertIn("AND `is_active`=1", rel[0])
        self.assertEqual(rel[1], (EDITOR, 7))
        self.assertIn("`rehold_date`=%s", ext[0])
        self.assertIn("AND `is_active`=1", ext[0])
        self.assertEqual(ext[1][0], "2026-12-12")

    def test_release_already_released(self):
        import writes
        db = FakeDB(rowcount=0)
        with patch_all(db):
            with self.assertRaises(writes.WriteError):
                uh._do_release({"project": "triveni", "id": 7, "flat_id": "701"}, EDITOR, "91")
        self.assertIn("alcove_sales.unit_hold_triveni", db.writes[0][0])

    def test_no_active_hold(self):
        import tasks
        with patch_all(FakeDB()):
            with self.assertRaises(tasks.ScopeError):
                uh.run(scope(EDITOR), "91", "prepare_unit_hold_extend", {"flat": "T5 8K"}, new_state())


class Job(unittest.TestCase):
    def job(self):
        return next(j for j in features.jobs() if j.name == "unit_hold_reminder")

    def test_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UNIT_HOLD_REMINDER", None)
            self.assertFalse(self.job().when(datetime(2026, 12, 11, 10, 0)))
            db = FakeDB({"unit_hold": [HOLD]})
            with patch_all(db) as sent:
                self.assertEqual(uh._remind(datetime(2026, 12, 14, 10, 0)), 0)
            self.assertEqual(sent["wa"], [])
            self.assertEqual(db.queries, [])

    def test_timing_and_once_per_hold(self):
        env = {"UNIT_HOLD_REMINDER": "1", "UNIT_HOLD_DAYS": "7", "UNIT_HOLD_REMIND_HOURS": "24"}
        with mock.patch.dict(os.environ, env):
            j = self.job()
            self.assertTrue(j.when(datetime(2026, 12, 11, 10, 0)))
            self.assertFalse(j.when(datetime(2026, 12, 11, 10, 5)))
            self.assertFalse(j.when(datetime(2026, 12, 11, 22, 0)))
            self.assertEqual(j.key(datetime(2026, 12, 11, 10, 0)), "2026-12-11 10")
            # held 2026-12-08 -> due 2026-12-15 00:00, reminder from 2026-12-14 00:00
            db = FakeDB({"alcove_sales.unit_hold ": [HOLD]})
            with patch_all(db) as sent:
                self.assertEqual(uh._remind(datetime(2026, 12, 13, 10, 0)), 0)
                self.assertEqual(uh._remind(datetime(2026, 12, 14, 10, 0)), 1)
                self.assertEqual(uh._remind(datetime(2026, 12, 14, 11, 0)), 0)   # once per hold
                self.assertEqual(uh._remind(datetime(2026, 12, 15, 10, 0)), 0)   # past due
            self.assertEqual(len(sent["wa"]), 1)
            self.assertIn("T5 8K", sent["wa"][0][1])
            self.assertNotIn("Zed", sent["wa"][0][1])   # no customer name

    def test_rehold_moves_due_date(self):
        env = {"UNIT_HOLD_REMINDER": "1"}
        h = dict(HOLD, rehold_date="2026-12-12")
        with mock.patch.dict(os.environ, env):
            with patch_all(FakeDB({"alcove_sales.unit_hold ": [h]})):
                self.assertEqual(len(uh.due_holds(datetime(2026, 12, 14, 10, 0))), 0)
                self.assertEqual(len(uh.due_holds(datetime(2026, 12, 18, 10, 0))), 1)


if __name__ == "__main__":
    unittest.main()
