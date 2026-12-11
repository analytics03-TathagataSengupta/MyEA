import unittest
from unittest import mock

import features
import features.insights as ins
import features.pc_desk as pc
import features.project_health as m
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
STRANGER = scope("AR000143", "Asker")
FULL = scope("AR002251", "Admin", all_access=True)
PC = scope("AR000367", "Project Coordinator")

PROJECTS = [
    {"project_name": "NEW KOLKATA - SANGAM", "aliases": '["Project Sangam", "IT NEW KOLKATA - SANGAM", "Sangam"]'},
    {"project_name": "NEW KOLKATA - TRIVENI", "aliases": "[]"},
    {"project_name": "NEW KOLKATA TRIVENI - MALL & MULTIPLEX", "aliases": '["New Kolkata Triveni Mall"]'},
    {"project_name": "NEW KOLKATA TRIVENI - CAM", "aliases": '["New Kolkata - Triveni CAM"]'},
    {"project_name": "THE CURVE", "aliases": '["The Curve", "Curve"]'},
    {"project_name": "ALCOVE DUETS", "aliases": '["Alcove Duets", "Duet"]'},
    {"project_name": "ADLLP - MAINTENANCE SANGAM", "aliases": "[]"},
]
COLS = {
    "fms_boq_estimation_26": {"task_id", "task_name", "current_stage", "status", "planned_end_time", "project",
                              "actual_emp_code", "fms_name", "is_view", "created_at"},
    "fms_ba_sangam": {"task_id", "task_name", "current_stage", "status", "planned_end_time", "project",
                      "actual_emp_id", "is_view"},
    "fms_ba_triveni": {"task_id", "task_name", "current_stage", "status", "planned_end_time", "project",
                       "actual_emp_id", "is_view"},
    "hr_joining_fms": {"task_id", "task_name", "current_stage", "status", "planned_end_time", "actual_emp_id"},
}


def routes(fail=()):
    def boom(_sql):
        raise RuntimeError("Table doesn't exist")

    r = {
        "fms_project": PROJECTS,
        "as oldest_due from `": [
            {"db": "fms_boq_estimation_26", "fms": "FMS - PREPARATION OF BOQ", "stage": "P2", "pv": "NEW KOLKATA - SANGAM",
             "n": 5, "overdue": 3, "oldest_due": "2026-11-01 10:00:00"},
            {"db": "fms_boq_estimation_26", "fms": "FMS - PREPARATION OF BOQ", "stage": "P3", "pv": "Sangam",
             "n": 2, "overdue": 0, "oldest_due": "2026-12-20 10:00:00"},
            {"db": "fms_ba_sangam", "fms": None, "stage": "P6A", "pv": "A", "n": 4, "overdue": 1,
             "oldest_due": "2026-12-01 10:00:00"}],
        "limit 3)": [
            {"db": "fms_boq_estimation_26", "task_id": "77", "task": "BOQ tower 3", "fms": "FMS - PREPARATION OF BOQ",
             "stage": "P2", "planned": "2026-11-01 10:00:00", "doer": "AR000500"}],
        "from bill_erp_data.task_updates": [
            {"kind": "ERP Bill", "stage": "Accounts", "pv": "IT NEW KOLKATA - SANGAM", "n": 6, "overdue": 2,
             "oldest_due": "2026-11-20 10:00:00"},
            {"kind": "ERP Bill", "stage": "Accounts", "pv": "THE CURVE", "n": 9, "overdue": 9,
             "oldest_due": "2026-10-20 10:00:00"}],
        "from rfi.rfi": [{"stage": "LINK2", "pv": "NEW KOLKATA - SANGAM", "n": 3, "overdue": 1,
                          "oldest_due": "2026-12-01 10:00:00"}],
        "from gate_in_out.gate_in_out": [{"stage": "Link-3", "pv": "NEW KOLKATA - SANGAM", "n": 2, "overdue": 2,
                                          "oldest_due": "2026-12-02 10:00:00"}],
        "from fms_purchase_26.tasks": [{"stage": "P5", "pv": "NEW KOLKATA - SANGAM", "n": 4, "overdue": 1,
                                        "oldest_due": "2026-12-03 10:00:00"}],
        "from requisition_issue.tasks": [
            {"loc": "Sangam Tower 5", "m": "Cup lock", "qty": 40, "reqs": 2, "oldest": "2026-11-01"},
            {"loc": "Triveni Mall basement", "m": "Cup lock", "qty": 10, "reqs": 1, "oldest": "2026-11-01"},
            {"loc": "ADLLP Maintenance Sangam", "m": "Ledger", "qty": 3, "reqs": 1, "oldest": "2026-11-01"}],
        "from alcovedb_2024.support_tickets": [
            {"id": 11, "task_name": "Sangam lift power issue", "status": "Pending", "doer": "AR000500",
             "due": "2026-12-01 10:00:00"},
            {"id": 12, "task_name": "Laptop repair", "status": "Pending", "doer": "AR000500", "due": None}],
        "employee_master": [{"Emp_Code": "AR000500", "name": "Doer Five"}],
    }
    for k in fail:
        r = {**{k: boom}, **r}
        r[k] = boom
    return r


class Base(unittest.TestCase):
    def setUp(self):
        m._cache.clear()
        p1 = mock.patch.object(pc, "_desk_dbs", lambda: COLS)
        p2 = mock.patch.object(ins, "fms_steps", lambda: {("fms_boq_estimation_26", "P2"): {"title": "Prepare BOQ"}})
        p3 = mock.patch.object(ins, "fms_defs", lambda: [
            {"fms_key": "ba_sangam", "task_db": "fms_ba_sangam", "title": "FMS - BUDGET ACTUAL SANGAM"}])
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)


class ResolveTests(Base):
    def test_names_and_aliases(self):
        with patch_all(FakeDB(routes())):
            self.assertEqual(m.resolve("sangam"), "NEW KOLKATA - SANGAM")
            self.assertEqual(m.resolve("Triveni"), "NEW KOLKATA - TRIVENI")
            self.assertEqual(m.resolve("triveni mall"), "NEW KOLKATA TRIVENI - MALL & MULTIPLEX")
            self.assertEqual(m.resolve("curve"), "THE CURVE")
            with self.assertRaises(tasks.ScopeError) as e:
                m.resolve("Prayag")
            self.assertIn("sales-only", str(e.exception))

    def test_text_project(self):
        with patch_all(FakeDB(routes())):
            self.assertEqual(m._text_project("Sangam Tower 5"), "NEW KOLKATA - SANGAM")
            self.assertEqual(m._text_project("Triveni Mall basement"), "NEW KOLKATA TRIVENI - MALL & MULTIPLEX")
            self.assertEqual(m._text_project("Triveni tower 2"), "NEW KOLKATA - TRIVENI")
            self.assertEqual(m._text_project("ADLLP Maintenance Sangam"), "ADLLP - MAINTENANCE SANGAM")
            self.assertIsNone(m._text_project("Laptop repair"))

    def test_master_unreadable_uses_fallback(self):
        db = FakeDB(routes(fail=("fms_project",)))
        with patch_all(db):
            self.assertEqual(m.resolve("Crown"), "ALCOVE CROWN")


class AccessTests(Base):
    def test_tool_visibility(self):
        self.assertFalse(m._may_any(STRANGER))
        self.assertTrue(m._may_any(PC))
        self.assertTrue(m._may_any(FULL))

    def test_stranger_refused(self):
        with patch_all(FakeDB(routes())):
            with self.assertRaises(tasks.ScopeError):
                features.run_tool(STRANGER, PHONE, "project_health", {"project": "Sangam"}, new_state())

    def test_coordinator_gets_card_not_comparison(self):
        with patch_all(FakeDB(routes())):
            out = m.run(PC, PHONE, "project_health", {"project": "Sangam"}, new_state())
            self.assertEqual(out["project"], "NEW KOLKATA - SANGAM")
            with self.assertRaises(tasks.ScopeError):
                m.run(PC, PHONE, "project_health_all", {}, new_state())


class CardTests(Base):
    def test_sections(self):
        db = FakeDB(routes())
        with patch_all(db):
            out = m.run(FULL, PHONE, "project_health", {"project": "Sangam"}, new_state())
        s = out["sections"]
        self.assertEqual(s["fms"]["open"], 11)
        self.assertEqual(s["fms"]["overdue"], 4)
        boq = next(f for f in s["fms"]["by_fms"] if f["fms"] == "FMS - PREPARATION OF BOQ")
        self.assertEqual(boq["steps"][0]["stage"], "P2 Prepare BOQ")
        self.assertEqual(s["fms"]["oldest_overdue"][0]["with"], "Doer Five")
        self.assertEqual(s["bills"]["open"], 15)        # the card's query is already filtered in SQL
        self.assertEqual(s["rfi"]["by_stage"][0]["stage"], "Link-2 (check)")
        self.assertEqual(s["gate"]["overdue"], 2)
        self.assertEqual(s["purchase"]["by_stage"][0]["stage"], "Purchase (indent -> CSQ -> PO)")
        self.assertEqual([l["location"] for l in s["scaffolding"]["locations"]], ["Sangam Tower 5"])
        self.assertEqual(s["tickets"]["open"], 1)
        # bounded, filtered queries: project values in SQL, Budget Actual Sangam by schema
        fms_q = next(q for q in db.queries if "as oldest_due from `" in q.lower())
        self.assertIn("'SANGAM'", fms_q)
        self.assertIn("`fms_ba_sangam`", fms_q)
        self.assertNotIn("`fms_ba_triveni`", fms_q)
        self.assertNotIn("hr_joining_fms", fms_q)          # no project column: not tied to a project
        bill_q = next(q for q in db.queries if "bill_erp_data" in q)
        self.assertIn("'IT NEW KOLKATA - SANGAM'", bill_q)

    def test_missing_source_listed_not_fatal(self):
        with patch_all(FakeDB(routes(fail=("from rfi.rfi",)))):
            out = m.run(FULL, PHONE, "project_health", {"project": "Sangam"}, new_state())
        self.assertNotIn("rfi", out["sections"])
        self.assertTrue(any(x.startswith("RFI") for x in out["sources_failed"]))
        self.assertIn("fms", out["sections"])

    def test_cache_5_minutes(self):
        db = FakeDB(routes())
        with patch_all(db):
            m.run(FULL, PHONE, "project_health", {"project": "Sangam"}, new_state())
            n = len(db.queries)
            m.run(FULL, PHONE, "project_health", {"project": "Sangam"}, new_state())
            self.assertEqual(len(db.queries), n)

    def test_pdf(self):
        st = new_state()
        with patch_all(FakeDB(routes())):
            out = m.run(FULL, PHONE, "project_health", {"project": "Sangam", "pdf": True}, st)
        self.assertEqual(out["pdf"], "attached")
        data, fname, mime = st["files"][0]
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertEqual(mime, "application/pdf")
        self.assertIn("SANGAM", fname)


class AllTests(Base):
    def test_comparison(self):
        st = new_state()
        with patch_all(FakeDB(routes())):
            out = m.run(FULL, PHONE, "project_health_all", {"pdf": True}, st)
        rows = {r["project"]: r for r in out["projects"]}
        self.assertEqual(rows["NEW KOLKATA - SANGAM"]["fms_open"], 11)
        self.assertEqual(rows["NEW KOLKATA - SANGAM"]["bills_open"], 6)
        self.assertEqual(rows["THE CURVE"]["bills_overdue"], 9)
        self.assertEqual(out["projects"][0]["project"], "THE CURVE")     # most overdue first
        self.assertEqual(rows["NEW KOLKATA TRIVENI - MALL & MULTIPLEX"]["scaffolding_out_qty"], 10)
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
