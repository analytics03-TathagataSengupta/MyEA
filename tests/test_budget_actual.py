import unittest

import features
import tasks
from features import budget_actual as B
from tests.fake import FakeDB, new_state, patch_all, scope

TITLES = [{"step_code": "P1A", "title": "CONSTRUCTION ACTUAL (EXPENDED) FOR PREVIOUS MONTH"},
          {"step_code": "P1D", "title": "SALARY ACTUAL (EXPENDED) FOR PREVIOUS MONTH"},
          {"step_code": "P3", "title": "PREPARE BUDGET VS ACTUAL FOR PREVIOUS MONTH AND UPTO PREVIOUS MONTH"},
          {"step_code": "P4", "title": "CHECK REPORT IS CORRECT?"}]

TASKS = [{"task_id": 101, "task_name": "BAS-Nov-26", "project": "ALL", "current_stage": "P3", "status": "Pending",
          "planned_end_time": "2026-12-05 18:30:00", "created_at": "2026-11-01 00:01:00", "doer": "Suman Kotal"},
         {"task_id": 102, "task_name": "BAS-Nov-26", "project": "A", "current_stage": "P2_JOIN",
          "status": "Completed", "planned_end_time": None, "created_at": "2026-11-01 00:01:00", "doer": None},
         {"task_id": 103, "task_name": "BAS-Nov-26", "project": "D", "current_stage": "P1D", "status": "Pending",
          "planned_end_time": "2026-11-05 18:30:00", "created_at": "2026-11-01 00:01:00", "doer": "Rahul Das"},
         {"task_id": 90, "task_name": "BAS-Oct-26", "project": "ALL", "current_stage": "Completed",
          "status": "Completed", "planned_end_time": None, "created_at": "2026-10-01 00:01:00", "doer": None}]


def routes(**over):
    r = {"alcovedb_2024.fms_step": TITLES,
         "FROM alcovedb_2024.fms_definition_access": [{"fms_id": 31, "emp_code": "AR000209"}],
         "FROM alcovedb_2024.fms_definition": [{"fms_id": 31, "fms_key": "ba_sangam"},
                                                {"fms_id": 32, "fms_key": "ba_curve"}],
         "FROM alcovedb_2024.fms_access": [{"emp_code": "AR000001"}],
         "task_updates u": [{"task_id": 90, "from_stage": "P3", "actual_time": "2026-10-20 12:00:00",
                             "has_file": 1}],
         "FROM fms_ba_sangam.tasks": TASKS}
    r.update(over)
    return r


class BudgetAccessTests(unittest.TestCase):
    def setUp(self):
        B._cache.clear()

    def test_listed_read_only(self):
        self.assertIn("budget_actual", [m.NAME for m in features.modules()])
        self.assertEqual(B.ACTIONS, {})

    def test_who(self):
        with patch_all(FakeDB(routes())):
            self.assertFalse(B.may_use(scope("AR000143")))
            self.assertTrue(B.may_use(scope("AR000143", all_access=True)))
            self.assertTrue(B.may_use(scope("AR000367")))                     # All Access Admin
            self.assertTrue(B.may_use(scope("AR000001")))                     # engine admin
            self.assertTrue(B.can_view(scope("AR000209"), "ba_sangam"))       # Sangam FMS viewer
            self.assertFalse(B.can_view(scope("AR000209"), "ba_curve"))

    def test_outsider_refused(self):
        with patch_all(FakeDB(routes())):
            with self.assertRaises(tasks.ScopeError):
                features.run_tool(scope("AR000143"), "91", "budget_vs_actual", {"project": "sangam"}, new_state())
            with self.assertRaises(tasks.ScopeError) as e:
                B.budget_vs_actual(scope("AR000209"), "curve")
        self.assertIn("The Curve", str(e.exception))

    def test_viewer_of_one_project_sees_only_it(self):
        with patch_all(FakeDB(routes())):
            out = B.budget_vs_actual(scope("AR000209"), "")
        self.assertEqual([p["project"] for p in out["projects"]], ["Sangam"])
        self.assertIn("The Curve", out["not_shown"])


class BudgetTests(unittest.TestCase):
    def setUp(self):
        B._cache.clear()

    def test_status_and_no_figures(self):
        db = FakeDB(routes())
        with patch_all(db):
            out = B.run(scope("AR000143", all_access=True), "91", "budget_vs_actual",
                        {"project": "Sangam", "head": "salary"}, new_state())
        self.assertFalse(out["figures_available"])
        self.assertIn("no budget, committed or actual amounts", out["why"])
        p = out["projects"][0]
        self.assertEqual(p["fms_db"], "fms_ba_sangam")
        nov = p["months"][0]
        self.assertEqual(nov["month"], "BAS-Nov-26")
        self.assertEqual(nov["state"], "In progress")
        self.assertEqual(nov["streams_in"], 1)
        self.assertEqual(nov["overdue_steps"], 2)
        self.assertEqual(nov["head_streams"][0]["stream"], "D")
        oct_ = p["months"][1]
        self.assertEqual(oct_["state"], "Completed")
        self.assertTrue(oct_["reports_submitted"][0]["file_attached"])
        self.assertIn("head_note", out)
        self.assertFalse(any("REPLACE(" in q for q in db.queries))

    def test_project_names(self):
        self.assertEqual(B._projects("Triveni Mall")[0][0], "ba_triveni_mall")
        self.assertEqual(B._projects("triveni")[0][0], "ba_triveni")
        self.assertEqual(B._projects("the curve")[0][0], "ba_curve")
        self.assertEqual(len(B._projects("")), 5)
        with self.assertRaises(tasks.ScopeError):
            B._projects("Calyx")

    def test_alerts(self):
        with patch_all(FakeDB(routes())):
            out = B.run(scope("AR000143", all_access=True), "91", "budget_alerts", {"project": "sangam"}, new_state())
        self.assertEqual(out["flagged_heads"], [])
        self.assertIn("not possible", out["heads_flagging"])
        self.assertEqual({a["alert"] for a in out["process_alerts"]}, {"Overdue step"})
        self.assertEqual(out["count"], 2)

    def test_pdf_attached(self):
        state = new_state()
        with patch_all(FakeDB(routes())):
            out = B.run(scope("AR000143", all_access=True), "91", "budget_vs_actual",
                        {"project": "sangam", "format": "pdf"}, state)
        self.assertEqual(len(state["files"]), 1)
        self.assertTrue(state["files"][0][0].startswith(b"%PDF"))
        self.assertEqual(out["attachment"]["file"], state["files"][0][1])

    def test_unreadable_schema_reported(self):
        def boom(sql):
            raise RuntimeError("You do not have access to 'fms_ba_sangam.tasks'.")
        with patch_all(FakeDB(routes(**{"FROM fms_ba_sangam.tasks": boom}))):
            out = B.budget_vs_actual(scope("AR000143", all_access=True), "sangam")
        self.assertIn("not readable", out["projects"][0]["error"])


if __name__ == "__main__":
    unittest.main()
