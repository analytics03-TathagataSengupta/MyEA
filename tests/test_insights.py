import unittest
from datetime import datetime, timedelta
from unittest import mock

import features
import features.insights as m
import features.pc_desk as pc
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
NOW = datetime(2026, 12, 11, 12, 0)
BOSS = scope("AR002251", "Owner", all_access=True)
HOD = scope("AR000500", "Hod Person", codes={"AR000500", "AR000501", "AR000502"}, is_hod=True)

PEOPLE = [
    {"Emp_Code": "AR000500", "name": "Hod Person", "Department": "Civil", "HOD_ID": "", "Reporting_DOER_id": "", "STATUS": "ACTIVE"},
    {"Emp_Code": "AR000501", "name": "Asha Roy", "Department": "Civil", "HOD_ID": "AR000500", "Reporting_DOER_id": "", "STATUS": "ACTIVE"},
    {"Emp_Code": "AR000502", "name": "Bimal Das", "Department": "Civil", "HOD_ID": "AR000500", "Reporting_DOER_id": "", "STATUS": "ACTIVE"},
    {"Emp_Code": "AR000900", "name": "Other Dept", "Department": "Purchase", "HOD_ID": "", "Reporting_DOER_id": "", "STATUS": "ACTIVE"},
]
DEFS = [{"fms_key": "fms_purchase_full_process", "task_db": "fms_purchase_26", "title": "FMS - PURCHASE"},
        {"fms_key": "new_labour_creation_fms", "task_db": "new_labour_creation_fms", "title": "FMS - NEW LABOUR CREATION"},
        {"fms_key": "wo_new_amendment_requisition_all_project", "task_db": "fms_amendment_requisition_all_project",
         "title": "FMS - NEW WO / AMENDMENT REQUISITION - ALL PROJECT"},
        {"fms_key": "wo_new_amendment_requisition_triveni_cam", "task_db": "fms_amendment_requisition_new_kolkata",
         "title": "FMS - NEW WO / AMENDMENT REQUISITION - NEW KOLKATA TRIVENI CAM"}]
STEPS = [{"task_db": "fms_purchase_26", "code": "P3", "title": "Release PO", "type": "process", "doer_rule": "fixed",
          "backups": "", "tat_value": 8, "tat_unit": "hours"},
         {"task_db": "fms_purchase_26", "code": "L1", "title": "Link", "type": "link", "doer_rule": "fixed",
          "backups": "", "tat_value": None, "tat_unit": "hours"}]


def item(kind, src, stage, doers, days_over, db="fms_purchase_26", tid="1"):
    dl = NOW - timedelta(days=days_over) if days_over is not None else NOW + timedelta(days=2)
    return {"kind": kind, "source": src, "db": db, "task_id": tid, "task": f"Task {tid}", "stage": stage,
            "doers": tuple(doers), "deadline": dl, "created": dl - timedelta(days=3),
            "days_over": days_over}


def routes(**extra):
    """extra patterns first: FakeDB answers with the FIRST pattern found."""
    r = dict(extra)
    for k, v in {"FROM alcovedb_2024.fms_step": STEPS, "FROM alcovedb_2024.fms_definition": DEFS,
                 "FROM alcovedb_2024.Employee_Master WHERE Emp_Code IN": PEOPLE}.items():
        r.setdefault(k, v)
    return r


class Base(unittest.TestCase):
    def setUp(self):
        m._meta.clear()
        m._people_cache.clear()
        m._tcols.clear()
        m._snap.update(at=0.0, data=None)
        m._tu.update(at=0.0, cols={})
        p = mock.patch.object(tasks, "now", lambda: NOW)
        p.start()
        self.addCleanup(p.stop)


class ToolsTest(Base):
    def test_tools_for_everyone(self):
        with patch_all(FakeDB()):
            names = {t["name"] for t in features.tools_for(HOD)}
        self.assertTrue({"insight_bottlenecks", "insight_team_scorecard", "insight_counts", "export_excel"} <= names)

    def test_window(self):
        a, b, _ = m.window("last_3_months")
        self.assertEqual((a.isoformat(), b.isoformat()), ("2026-09-12", "2026-12-11"))
        a, b, _ = m.window("last_45_days")
        self.assertEqual((b - a).days, 44)
        self.assertEqual(m.window("all")[:2], (None, None))
        with self.assertRaises(tasks.ScopeError):
            m.window("fortnight")
        with self.assertRaises(tasks.ScopeError):
            m.window("range", "2025-01-01", "2026-12-01")


class SnapshotTest(Base):
    def test_sources_inactive_and_cutoff(self):
        fms = [{"source_db": "fms_purchase_26", "task_id": 7, "task_name": "Cement", "current_stage": "P3",
                "planned_end_time": NOW - timedelta(days=5), "fms_name": None, "doer_code": "AR000501"},
               {"source_db": "fms_purchase_26", "task_id": 8, "task_name": "Old", "current_stage": "P3",
                "planned_end_time": datetime(2026, 2, 1), "fms_name": None, "doer_code": "AR000501"},
               {"source_db": "fms_purchase_26", "task_id": 9, "task_name": "Gone", "current_stage": "P3",
                "planned_end_time": NOW, "fms_name": None, "doer_code": "AR000777"}]
        bill = [{"source_db": pc.PC_ERP_BILL_DB, "task_id": 70000000000001, "task_name": "Bill", "current_stage": "Accounts",
                 "planned_end_time": NOW + timedelta(days=1), "fms_name": "Billing Data", "doer_code": "AR000502"}]
        db = FakeDB(routes(**{"FROM alcovedb_2024.delegation_tasks d": [
            {"task_id": 55, "doer_code": "AR000502", "task_name": "Site report", "created_at": "2026-12-01 10:00:00",
             "planned": "2026-12-05 18:00:00"}]}))
        with patch_all(db), \
                mock.patch.object(pc, "_fetch_fms", lambda: (fms, ["FMS group (3 schemas): boom"])), \
                mock.patch.object(pc, "_fetch_tickets", lambda: []), \
                mock.patch.object(pc, "_fetch_checklist", lambda: []), \
                mock.patch.object(pc, "_fetch_erp_bill", lambda: bill), \
                mock.patch.object(pc, "_fetch_gate", lambda: (_ for _ in ()).throw(RuntimeError("down"))), \
                mock.patch.object(pc, "_fetch_rfi", lambda: []), \
                mock.patch.object(pc, "_inactive", lambda: {"AR000777"}):
            snap = m.snapshot()
        ids = {(i["kind"], i["task_id"]) for i in snap["items"]}
        self.assertEqual(ids, {("FMS", "7"), ("Billing Data", "70000000000001"), ("Delegation", "55")})
        p7 = next(i for i in snap["items"] if i["task_id"] == "7")
        self.assertEqual(p7["source"], "FMS - PURCHASE")
        self.assertAlmostEqual(p7["days_over"], 5.0)
        self.assertTrue(any("Gate In/Out" in f for f in snap["failed"]))
        self.assertTrue(any("FMS group" in f for f in snap["failed"]))
        self.assertTrue(all("REPLACE(" not in q for q in db.queries))


class BottleneckTest(Base):
    ITEMS = ([item("FMS", "FMS - PURCHASE", "P3", ["AR000501"], d, tid=str(i)) for i, d in
              enumerate([40, 35, 32, 20, 10, 5], 1)]
             + [item("FMS", "FMS - PURCHASE", "P3", ["AR000502"], 2, tid="7")]
             + [item("Support Ticket", "Support Ticket", "Pending", ["AR000502"], 1, db="support_ticket", tid="8")]
             + [item("FMS", "FMS - PURCHASE", "P3", ["AR000900"], 50, tid="9")]
             + [item("Checklist", "Checklist", "Freq D", ["AR000501"], None, db="checklist", tid="10")])

    def patches(self, done_last=None, done_prev=None):
        done_last = done_last if done_last is not None else [
            {"db": "fms_purchase_26", "step": "P3", "doer": "AR000501", "n": 4, "on_time": 1},
            {"db": "fms_purchase_26", "step": "P3", "doer": "AR000900", "n": 50, "on_time": 50}]
        done_prev = done_prev if done_prev is not None else [
            {"db": "fms_purchase_26", "step": "P3", "doer": "AR000501", "n": 10, "on_time": 9}]
        snap = {"as_of": NOW, "items": [dict(i) for i in self.ITEMS], "failed": []}
        m._tu.update(at=1e18, cols={"fms_purchase_26": {"from_stage"}})

        def comp(a, b):
            return (done_last if b == NOW.date() else done_prev), []
        return [mock.patch.object(m, "snapshot", lambda force=False: snap),
                mock.patch.object(m, "fms_completions", comp)]

    def run_tool(self, sc, args, db):
        st = new_state()
        ps = self.patches()
        for p in ps:
            p.start()
        try:
            with patch_all(db):
                return m.run(sc, PHONE, "insight_bottlenecks", args, st), st
        finally:
            for p in ps:
                p.stop()

    def test_team_only_for_hod(self):
        db = FakeDB(routes())
        out, st = self.run_tool(HOD, {"days": 30}, db)
        self.assertEqual(out["totals"]["pending"], 9)            # AR000900's item left out
        top = out["top_bottlenecks"][0]
        self.assertEqual((top["source"], top["step"], top["step_title"]), ("FMS - PURCHASE", "P3", "Release PO"))
        self.assertEqual(top["pending"], 7)
        self.assertEqual(top["held_by"][0]["name"], "Asha Roy")
        self.assertEqual(top["held_by"][0]["share_pct"], 86)
        self.assertEqual(top["completed_last_30d"], 4)          # AR000900's 50 completions not counted
        self.assertEqual(top["completed_prev_30d"], 10)
        hints = " ".join(top["how_to_clear"])
        self.assertIn("Asha Roy holds 86%", hints)
        self.assertIn("no backup doer", hints)
        self.assertIn("Completions fell from 10 to 4", hints)
        self.assertNotIn("measured", out["money_at_stake"])
        self.assertNotIn("Other Dept", str(out))
        self.assertEqual(st["last_table"]["rows"][0][1], "FMS - PURCHASE")
        self.assertFalse(any("fms_purchase_26.tasks" in q for q in db.queries))

    def test_full_access_company_and_money(self):
        db = FakeDB(routes(**{"FROM fms_purchase_26.tasks": [
            {"stage": "P3", "n": 9, "priced": 4, "value": "125000.50"}]}))
        out, _ = self.run_tool(BOSS, {}, db)
        self.assertEqual(out["totals"]["pending"], 10)
        self.assertEqual(out["scope"], "whole company")
        top = out["top_bottlenecks"][0]
        self.assertEqual(top["pending"], 8)
        self.assertEqual(top["completed_last_30d"], 54)
        money = out["money_at_stake"]["measured"][0]
        self.assertEqual((money["total_rupees"], money["items_with_price"]), (125000, 4))
        self.assertTrue(any("WO requisitions" in s for s in out["money_at_stake"]["not_measurable"]))
        self.assertEqual(out["top_holders"][0]["name"], "Asha Roy")

    def test_department_filter(self):
        db = FakeDB(routes())
        out, _ = self.run_tool(BOSS, {"department": "Purchase"}, db)
        self.assertEqual(out["totals"]["pending"], 1)
        self.assertEqual(out["top_bottlenecks"][0]["completed_last_30d"], 50)

    def test_under_outside_scope_refused(self):
        db = FakeDB(routes(**{"Person_Accountable LIKE": []}))
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(HOD, {"under": "AR000900"}, db)


class CompletionsSqlTest(Base):
    def test_branch_rules(self):
        sql = m._done_branch("fms_purchase_26", {"task_id", "from_stage", "to_stage", "planned_end_time",
                                                  "actual_time", "submit_id", "emp_id"},
                             NOW.date() - timedelta(days=29), NOW.date(), {"fms_purchase_26": {"L1"}})
        self.assertIn("u.`submit_id`", sql)
        self.assertIn("u.`emp_id`", sql)
        self.assertLess(sql.index("submit_id"), sql.index("emp_id"))       # EM candidate order
        self.assertIn("NOT IN ('L1')", sql)
        self.assertIn("'PARALLEL'", sql)
        self.assertIn("'cancelled'", sql)
        self.assertNotIn("REPLACE(", sql)
        self.assertIsNone(m._done_branch("x", {"actual_time", "from_stage"}, NOW.date(), NOW.date(), {}))


class ScorecardTest(Base):
    def run_tool(self, sc, args, db, done=None):
        snap = {"as_of": NOW, "failed": [], "items": [
            item("FMS", "FMS - PURCHASE", "P3", ["AR000502"], 12, tid="1"),
            item("FMS", "FMS - PURCHASE", "P3", ["AR000502"], 3, tid="2"),
            item("Delegation", "Delegation", "", ["AR000502"], 40, db="delegation", tid="3")]}
        done = done if done is not None else [
            {"db": "fms_purchase_26", "step": "P3", "doer": "AR000501", "n": 5, "on_time": 5},
            {"db": "fms_purchase_26", "step": "P3", "doer": "AR000900", "n": 9, "on_time": 1}]
        st = new_state()
        with patch_all(db), mock.patch.object(m, "snapshot", lambda force=False: snap), \
                mock.patch.object(m, "fms_completions", lambda a, b: (done, [])):
            return m.run(sc, PHONE, "insight_team_scorecard", args, st), st

    def db(self):
        return FakeDB(routes(**{
            "FROM alcove_checklist.checklist_data c": [
                {"emp": "AR000501", "total": 20, "done": 20, "late": 1},
                {"emp": "AR000502", "total": 20, "done": 12, "late": 6},
                {"emp": "AR000500", "total": 2, "done": 2, "late": 0},
                {"emp": "AR000900", "total": 30, "done": 30, "late": 0}],
            "FROM alcovedb_2024.delegation_tasks d": [{"emp": "AR000502", "total": 4, "done": 2, "late": 2}],
            "FROM alcovedb_2024.support_tickets s": []}))

    def test_hod_team(self):
        db = self.db()
        out, st = self.run_tool(HOD, {}, db)
        self.assertEqual(out["who"], "your team")
        names = [r["name"] for r in out["ranking"]]
        self.assertEqual(names, ["Asha Roy", "Bimal Das"])
        self.assertEqual(out["not_ranked_too_few_items"], ["Hod Person"])
        asha = out["top_3"][0]
        self.assertEqual((asha["due"], asha["done"], asha["on_time"]), (25, 25, 24))
        self.assertIn("nothing overdue now", asha["why"])
        self.assertEqual(out["needs_support_3"], [])              # only two ranked: no bottom group
        bimal = out["ranking"][1]
        self.assertEqual(bimal["due"], 20 + 4 + 2)                 # + two FMS steps past deadline in period
        self.assertEqual(bimal["overdue_now"], 3)
        self.assertEqual(bimal["oldest_overdue"]["days"], 40)
        self.assertNotIn("Other Dept", str(out))
        sqls = [q for q in db.queries if "checklist_data" in q]
        self.assertIn("'AR000501'", sqls[0])
        self.assertNotIn("'AR000900'", sqls[0])
        self.assertEqual(len(st["last_table"]["rows"]), 3)

    def test_needs_support_reasons(self):
        db = FakeDB(routes(**{"FROM alcove_checklist.checklist_data c": [
            {"emp": f"AR00050{i}", "total": 10, "done": 10 - i, "late": 0} for i in range(0, 3)] + [
            {"emp": "AR000900", "total": 10, "done": 2, "late": 0}, {"emp": "AR000901", "total": 10, "done": 9, "late": 0}],
            "Emp_Code IN": PEOPLE + [{"Emp_Code": "AR000901", "name": "Fifth Person", "Department": "IT",
                                      "STATUS": "ACTIVE"}],
            "Emp_Code FROM alcovedb_2024.Employee_Master": [{"Emp_Code": c} for c in
                                                            ("AR000500", "AR000501", "AR000502", "AR000900", "AR000901")]}))
        out, _ = self.run_tool(BOSS, {"who": "company"}, db, done=[])
        self.assertEqual(len(out["top_3"]), 3)
        self.assertEqual(out["needs_support_3"][0]["name"], "Other Dept")
        self.assertIn("Checklist not done: 8", out["needs_support_3"][0]["why"])
        self.assertNotIn("worst", str(out).lower())

    def test_refusals(self):
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(HOD, {"who": "company"}, self.db())
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(BOSS, {}, self.db())                     # full access must say whom
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(HOD, {"who": "AR000900"}, self.db())      # outside the HOD's scope

    def test_under_reporting_authority(self):
        db = FakeDB(routes(**{
            "Person_Accountable LIKE": [{"Emp_Code": "AR000979", "name": "Yashaswi Shroff"},
                                        {"Emp_Code": "AR000166", "name": "Yashaswi Shroff"}],
            "Emp_Code IN": PEOPLE + [{"Emp_Code": c, "name": "Yashaswi Shroff", "STATUS": "ACTIVE"}
                                     for c in ("AR000979", "AR000166")],
            "Emp_Code FROM alcovedb_2024.Employee_Master": [{"Emp_Code": "AR000501"}, {"Emp_Code": "AR000502"}],
            "FROM alcove_checklist.checklist_data c": [{"emp": "AR000501", "total": 6, "done": 6, "late": 0}]}))
        out, _ = self.run_tool(BOSS, {"under": "Yashaswi Shroff"}, db, done=[])
        self.assertEqual(out["who"], "team under Yashaswi Shroff")
        q = next(q for q in db.queries if "Reporting_DOER_id" in q and "HOD_ID" in q and "Emp_Code FROM" in q)
        self.assertIn("'AR000979'", q)
        self.assertIn("'AR000166'", q)


class CountsTest(Base):
    COLS = {"new_labour_creation_fms": {"task_id", "task_name", "task_details", "current_stage", "status",
                                        "created_at", "created_emp_id", "actual_emp_id", "project",
                                        "labour_library", "planned_end_time", "is_view", "location"},
            "fms_purchase_26": {"task_id", "task_name", "current_stage", "status", "created_at", "created_emp_code",
                                "actual_emp_code", "project", "planned_end_time", "is_view"},
            "fms_amendment_requisition_all_project": {"task_id", "task_name", "current_stage", "status",
                                                      "created_at", "created_emp_id", "actual_emp_id",
                                                      "planned_end_time", "is_view"},
            "fms_amendment_requisition_new_kolkata": {"task_id", "task_name", "current_stage", "status",
                                                      "created_at", "created_emp_id", "actual_emp_id",
                                                      "planned_end_time", "is_view"}}

    def run_tool(self, sc, args, db):
        st = new_state()
        with patch_all(db), mock.patch.object(m, "_tasks_cols", lambda d: self.COLS.get(d, set())):
            return m.run(sc, PHONE, "insight_counts", args, st), st

    def test_resolve_sources(self):
        with patch_all(FakeDB(routes())), mock.patch.object(m, "_tasks_cols", lambda d: self.COLS.get(d, set())):
            self.assertEqual([d for d, _ in m.resolve_sources("labour creations")], ["new_labour_creation_fms"])
            self.assertEqual([d for d, _ in m.resolve_sources("WO requisition")],
                             ["fms_amendment_requisition_all_project", "fms_amendment_requisition_new_kolkata"])
            self.assertEqual([d for d, _ in m.resolve_sources("labour creation, work orders or purchase orders")],
                             ["new_labour_creation_fms", "fms_amendment_requisition_all_project",
                              "fms_amendment_requisition_new_kolkata", "fms_purchase_26"])
            self.assertEqual(m.resolve_sources("delegation")[0][0], "delegation")
            with self.assertRaises(tasks.ScopeError):
                m.resolve_sources("spaceship")

    def test_labour_raised_last_3_months_by_library(self):
        db = FakeDB(routes(**{"FROM `new_labour_creation_fms`.`tasks` t": [
            {"g": "Standard Library Alcove", "st": "Completed", "n": 40, "overdue": 0},
            {"g": "Standard Library Alcove", "st": "Pending", "n": 5, "overdue": 3},
            {"g": "Alcove Library", "st": "Completed", "n": 25, "overdue": 0},
            {"g": "", "st": "Cancelled", "n": 2, "overdue": 0}]}))
        out, st = self.run_tool(BOSS, {"fms": "labour creation", "period": "last_3_months",
                                       "group_by": "library"}, db)
        self.assertEqual(out["total"], 72)
        self.assertEqual(out["by_status"], {"Completed": 65, "Pending": 5, "Cancelled": 2})
        self.assertEqual(out["overdue_among_pending"], 3)
        self.assertEqual(out["groups"][0], {"group": "Standard Library Alcove", "total": 45, "Completed": 40,
                                            "Pending": 5, "overdue": 3})
        self.assertEqual(out["groups"][-1]["group"], "(not recorded)")
        sql = next(q for q in db.queries if "new_labour_creation_fms" in q)
        self.assertIn("t.`labour_library`", sql)
        self.assertIn("t.`created_at` >= '2026-09-12 00:00:00'", sql)
        self.assertIn("t.`is_view` = 1", sql)
        self.assertEqual(st["last_table"]["columns"][:2], ["Library", "Total"])

    def test_pending_raised_by_two_people_with_details(self):
        db = FakeDB(routes(**{
            "Person_Accountable LIKE '%Khushboo%Dhanuka%'": [{"Emp_Code": "AR001100", "name": "Khushboo Dhanuka"}],
            "Person_Accountable LIKE '%Arijit%Roy%'": [{"Emp_Code": "AR001200", "name": "Arijit Roy"}],
            "Emp_Code IN": PEOPLE + [{"Emp_Code": "AR001100", "name": "Khushboo Dhanuka", "STATUS": "ACTIVE"},
                                     {"Emp_Code": "AR001200", "name": "Arijit Roy", "STATUS": "ACTIVE"}],
            "ORDER BY t.`created_at` DESC": [{"task_id": 12, "task": "Shuttering labour", "stage": "P2",
                                              "status": "Pending", "raiser": "AR001100", "doer": "AR000501",
                                              "raised_on": "2026-12-01 10:00", "deadline": "2026-12-03 18:00"}],
            "GROUP BY g, st": [{"g": "", "st": "Pending", "n": 1, "overdue": 1}]}))
        out, _ = self.run_tool(BOSS, {"fms": "labour creation, WO requisition, purchase", "status": "pending",
                                      "raised_by": "Khushboo Dhanuka or Arijit Roy", "details": True}, db)
        self.assertEqual(out["raised_by"], ["Khushboo Dhanuka", "Arijit Roy"])
        self.assertEqual(out["total"], 4)                              # one per FMS schema in the fake
        self.assertEqual(out["period"], "all open items (any raise date)")
        t = out["tasks"][0]
        self.assertEqual((t["raised_by"], t["doer"]), ("Khushboo Dhanuka", "Asha Roy"))
        for q in db.queries:
            if "GROUP BY g, st" in q:
                self.assertIn("IN ('AR001100','AR001200')", q)
                self.assertIn("LOWER(t.`status`) = 'pending'", q)
                self.assertNotIn("created_at` >=", q)
                self.assertNotIn("REPLACE(", q)

    def test_raised_by_close_spelling(self):
        db = FakeDB(routes(**{
            "LIKE '%Khushboo%Dhanuka%'": [],
            "LIKE '%Dhanuka%'": [{"Emp_Code": "AR000759", "name": "Khusboo Dhanuka"},
                                 {"Emp_Code": "AR000739", "name": "Pawan Kumar Dhanuka"}],
            "GROUP BY g, st": [{"g": "", "st": "Pending", "n": 1, "overdue": 0}]}))
        out, _ = self.run_tool(BOSS, {"fms": "purchase", "status": "pending", "raised_by": "Khushboo Dhanuka"}, db)
        self.assertTrue(any("Khusboo Dhanuka" in n for n in out["notes"]))
        q = next(q for q in db.queries if "GROUP BY g, st" in q)
        self.assertIn("IN ('AR000759')", q)
        with self.assertRaises(tasks.ScopeError):                    # nothing close enough
            self.run_tool(BOSS, {"fms": "purchase", "raised_by": "Zebediah Dhanuka"}, db)

    def test_non_full_scope_and_refusal(self):
        db = FakeDB(routes(**{"GROUP BY g, st": [{"g": "", "st": "Pending", "n": 2, "overdue": 0}]}))
        out, _ = self.run_tool(HOD, {"fms": "purchase", "status": "pending"}, db)
        q = next(q for q in db.queries if "GROUP BY g, st" in q)
        self.assertIn("'AR000501'", q)
        self.assertIn("t.`created_emp_code`", q)
        self.assertIn("t.`actual_emp_code`", q)
        self.assertTrue(any("people you may see" in n for n in out["notes"]))
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(HOD, {"fms": "purchase", "raised_by": "AR000900"}, FakeDB(routes()))
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(HOD, {"fms": "purchase", "group_by": "colour"}, FakeDB(routes()))

    def test_delegation_counts(self):
        db = FakeDB(routes(**{"FROM alcovedb_2024.delegation_tasks t": [
            {"g": "AR000501", "st": "Pending", "n": 3, "overdue": 1}]}))
        out, _ = self.run_tool(HOD, {"fms": "delegation", "status": "pending", "group_by": "doer"}, db)
        self.assertEqual(out["groups"][0]["group"], "Asha Roy (AR000501)")
        q = next(q for q in db.queries if "delegation_tasks t" in q)
        self.assertIn("MIN(created_at) AS raised", q)
        self.assertIn("t.status NOT IN ('Complete','Cancel')", q)

    def test_project_text_is_sanitized(self):
        db = FakeDB(routes())
        self.run_tool(BOSS, {"fms": "purchase", "project": "Sangam'; DROP TABLE x;--"}, db)
        q = next(q for q in db.queries if "GROUP BY g, st" in q)
        self.assertIn("LIKE '%Sangam DROP TABLE x--%'", q)


if __name__ == "__main__":
    unittest.main()
