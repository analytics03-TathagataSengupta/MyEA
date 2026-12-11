import unittest
from collections import Counter
from datetime import date, datetime
from unittest import mock

import features
import features.fms_flowchart as flow
import features.insights as ins
import features.reports_process as m
import features.sales_reports as sr
import pdf_report
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
STRANGER = scope("AR000143", "Asker")
FULL = scope("AR002251", "Admin", all_access=True)
SALES = scope("AR002252", "Sales Head")          # in sales_reports.SB_MENU_ALLOWED
NOW = datetime(2026, 12, 11, 12, 0, 0)

TCOLS = {"task_id", "task_name", "current_stage", "status", "planned_end_time", "project", "actual_emp_code",
         "created_emp_code", "created_at", "actual_time", "is_view", "fms_name"}
UCOLS = {"update_id", "task_id", "from_stage", "to_stage", "planned_end_time", "actual_time", "submit_id",
         "actual_doer"}
CATALOG = [{"fms_id": 7, "fms_key": "new_labour_creation", "title": "FMS - NEW LABOUR CREATION",
            "menu_group": "", "status": "published"}]
DEF = [{"fms_id": 7, "fms_key": "new_labour_creation", "title": "FMS - NEW LABOUR CREATION",
        "task_db": "new_labour_creation_fms", "current_version": 3, "status": "published"}]
STEPS = [{"code": "P1", "title": "CHECK RATE", "type": "process", "sort": 1, "tat_value": 1, "tat_unit": "days",
          "deadline_rule": "after_previous"},
         {"code": "P2", "title": "APPROVE", "type": "decision", "sort": 2, "tat_value": 4, "tat_unit": "hours",
          "deadline_rule": "after_previous"},
         {"code": "P3", "title": "CREATE IN ERP", "type": "process", "sort": 3, "tat_value": 2, "tat_unit": "hours",
          "deadline_rule": "after_previous"}]
EMP = [{"Emp_Code": c, "name": n, "Department": "Civil", "HOD_ID": "", "Reporting_DOER_id": "", "STATUS": "ACTIVE"}
       for c, n in (("AR000500", "Ravi Das"), ("AR000501", "Mita Sen"), ("AR000143", "Asker"))]


def fms_routes(empty=False, viewer=False):
    r = {"fms_definition_access": [{"role": "viewer"}] if viewer else [],
         "task_db, current_version": DEF, "menu_group": CATALOG, "from alcovedb_2024.fms_step": STEPS,
         "from alcovedb_2024.employee_master where emp_code in": EMP}
    if empty:
        return r
    r.update({
        "rp_raised": [{"m": "2026-10", "rp_raised": 40, "completed": 30, "cancelled": 4},
                      {"m": "2026-11", "rp_raised": 50, "completed": 35, "cancelled": 6}],
        "rp_back": [{"k": "P1", "n": 60, "avg_v": 30.0, "med_v": 20.0, "p80_v": 50.0, "has_due": 60, "on_time": 20,
                     "late_h": 400.0, "rp_back": 0},
                    {"k": "P2", "n": 55, "avg_v": 80.0, "med_v": 70.0, "p80_v": 120.0, "has_due": 55, "on_time": 10,
                     "late_h": 3000.0, "rp_back": 12},
                    {"k": "P3", "n": 50, "avg_v": 3.0, "med_v": 2.0, "p80_v": 4.0, "has_due": 50, "on_time": 48,
                     "late_h": 5.0, "rp_back": 0}],
        "partition by k order by v": [{"k": "2026-10", "n": 28, "avg_v": 6.0, "med_v": 5.0, "p80_v": 9.0},
                                      {"k": "2026-11", "n": 33, "avg_v": 7.0, "med_v": 6.0, "p80_v": 11.0},
                                      {"k": "ALL", "n": 61, "avg_v": 6.5, "med_v": 5.5, "p80_v": 10.0}],
        "group by step, doer": [{"db": "new_labour_creation_fms", "step": "P2", "doer": "AR000500", "n": 40,
                                 "on_time": 5},
                                {"db": "new_labour_creation_fms", "step": "P2", "doer": "AR000143", "n": 15,
                                 "on_time": 5}],
        "rp_open": [{"step": "P2", "holder": "AR000500", "rp_open": 9, "overdue": 7, "days_over": 35.0},
                    {"step": "P2", "holder": "AR000501", "rp_open": 2, "overdue": 0, "days_over": 0},
                    {"step": "P3", "holder": "AR000501", "rp_open": 1, "overdue": 0, "days_over": 0}],
        "rp_cx": [{"m": "2026-11", "step": "P2", "reason": "Duplicate request, call 9876543210", "rp_cx": 6},
                  {"m": "2026-10", "step": "P1", "reason": "duplicate request call 98765 43210", "rp_cx": 2},
                  {"m": "2026-10", "step": "P1", "reason": "Rate not agreed", "rp_cx": 2}]})
    return r


class Base(unittest.TestCase):
    def setUp(self):
        flow._CATALOG.update(at=0.0, rows=None)
        ins._people_cache.clear()
        m._cache.clear()
        self.built = []
        real = pdf_report.build

        def build(title, subtitle="", sections=None, prepared_for=""):
            self.built.append((title, sections))
            return real(title, subtitle, sections, prepared_for)
        patches = [mock.patch.object(tasks, "now", lambda: NOW), mock.patch.object(pdf_report, "build", build),
                   mock.patch.object(ins, "_tasks_cols", lambda db: TCOLS),
                   mock.patch.object(m, "_tu_cols", lambda db: UCOLS)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def chart_types(self):
        return [c["type"] for _, secs in self.built for s in secs for c in (s.get("charts") or [])]


class FmsPerformance(Base):
    def run_tool(self, who, routes, args=None):
        db = FakeDB(routes)
        st = new_state()
        with patch_all(db):
            out = m.run(who, PHONE, "report_fms_performance", args or {"fms": "labour creation", "months": 3}, st)
        return out, st, db

    def test_full_access_pdf_findings_and_charts(self):
        out, st, db = self.run_tool(FULL, fms_routes())
        self.assertEqual(out["coverage"], "whole FMS")
        self.assertEqual(out["totals"]["raised"], 90)
        self.assertEqual(out["totals"]["cancelled"], 10)
        self.assertEqual(out["totals"]["median_cycle_days"], 5.5)
        self.assertEqual(out["slowest_steps"][0]["step"], "P2")
        drivers = " ".join(out["slowest_steps"][0]["drivers"])
        self.assertIn("sent back", drivers)
        self.assertIn("Ravi Das holds", drivers)
        self.assertTrue(any("Duplicate request" in f for f in out["findings"]))
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))
        self.assertIn(st["files"][0][1], out["pdf"])
        self.assertTrue({"line", "hbar", "bar", "stacked", "pie"} <= set(self.chart_types()))
        # phone-like digit runs are masked in the reasons shown
        reasons = [r for _, secs in self.built for s in secs if s.get("heading") == "Cancellations"
                   for r in s["table"]["rows"]]
        self.assertFalse(any("9876543210" in str(r) for r in reasons))
        # company-wide: no people filter in the step SQL
        sql = next(q for q in db.queries if "rp_back" in q)
        self.assertNotIn("AR000143", sql)
        self.assertIn("LAG(u.actual_time)", sql)

    def test_non_viewer_gets_only_team_slice(self):
        out, st, db = self.run_tool(STRANGER, fms_routes())
        self.assertIn("only tasks", out["coverage"])
        for marker in ("rp_raised", "rp_back", "rp_open", "rp_cx"):
            sql = next(q for q in db.queries if marker in q)
            self.assertIn("'AR000143'", sql, marker)
        # done-by rows of people outside the scope are dropped
        p2 = next(s for _, secs in self.built for s in secs if s.get("heading") == "Steps: allowed vs actual")
        p2row = next(r for r in p2["table"]["rows"] if r[0] == "P2")
        self.assertNotIn("Ravi Das", p2row[10])
        self.assertIn("Asker", p2row[10])

    def test_fms_viewer_sees_whole_fms(self):
        out, _, db = self.run_tool(STRANGER, fms_routes(viewer=True))
        self.assertEqual(out["coverage"], "whole FMS")
        self.assertNotIn("'AR000143'", next(q for q in db.queries if "rp_back" in q))

    def test_empty_data_still_reports(self):
        out, st, _ = self.run_tool(FULL, fms_routes(empty=True))
        self.assertIn("No ", out["findings"][0])
        self.assertEqual(out["slowest_steps"], [])
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))

    def test_legacy_fms_refused(self):
        with self.assertRaises(tasks.ScopeError) as cx:
            self.run_tool(FULL, fms_routes(), {"fms": "scaffolding"})
        self.assertIn("hard-coded", str(cx.exception))

    def test_ambiguous_name_asks(self):
        with mock.patch.object(flow, "resolve", lambda t: ("choose", [{"key": "a", "title": "A"},
                                                                      {"key": "b", "title": "B"}])):
            out, st, _ = self.run_tool(FULL, fms_routes())
        self.assertEqual(len(out["need_choice"]), 2)
        self.assertEqual(st["files"], [])

    def test_unknown_name(self):
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(FULL, fms_routes(), {"fms": "zzzz qqqq"})


def deleg_routes(empty=False):
    r = {"from alcovedb_2024.employee_master where emp_code in": EMP}
    if empty:
        return r
    r = {
        "rp_opened": [{"m": "2026-10", "rp_opened": 120}, {"m": "2026-11", "rp_opened": 100},
                      {"m": "2026-12", "rp_opened": 30}],
        "rp_closed": [{"m": "2026-10", "rp_closed": 80}, {"m": "2026-11", "rp_closed": 90}],
        "rp_open": [{"emp": "AR000500", "name": "Ravi Das", "dept": "Civil", "inactive": 0, "rp_open": 60,
                     "overdue": 40, "late_days": 4000.0, "stale": 30, "self_raised": 10, "oldest": "2025-01-02",
                     "a0": 10, "a1": 5, "a2": 5, "a3": 10, "a4": 20, "a5": 10},
                    {"emp": "AR000777", "name": "Gone Person", "dept": "Accounts", "inactive": 1, "rp_open": 12,
                     "overdue": 12, "late_days": 2400.0, "stale": 12, "self_raised": 0, "oldest": "2025-03-01",
                     "a0": 0, "a1": 0, "a2": 0, "a3": 0, "a4": 2, "a5": 10}],
        "rp_given": [{"giver": "AR000501", "rp_given": 50, "to_others": 50, "overdue": 30, "stale": 20, "people": 4},
                     {"giver": "AR000500", "rp_given": 10, "to_others": 0, "overdue": 5, "stale": 2, "people": 1}],
        "m.mn = d.created_at": [{"emp": "AR000500", "task_id": "T000123", "task_name": "Fix pump, call 9876543210",
                                 "created_at": "2025-01-02 10:00:00", "planned": "2025-01-10 10:00:00"}],
        **r}
    return r


class DelegationHealth(Base):
    def run_tool(self, who, routes, args=None):
        db = FakeDB(routes)
        st = new_state()
        with patch_all(db):
            out = m.run(who, PHONE, "report_delegation_health", args or {}, st)
        return out, st, db

    def test_company_report(self):
        out, st, db = self.run_tool(FULL, deleg_routes())
        t = out["totals"]
        self.assertEqual((t["open"], t["overdue"], t["stale"], t["with_inactive_people"]), (72, 52, 42, 12))
        self.assertEqual(t["avg_days_late"], round(6400 / 52, 1))
        self.assertEqual(out["ageing"]["> 1 year"], 20)
        text = " ".join(out["findings"])
        self.assertIn("who have left (INACTIVE)", text)
        self.assertIn("no update for over 60 days", text)
        self.assertEqual(out["top_delegators"][0]["delegator"], "Mita Sen")
        self.assertEqual(len(out["top_delegators"]), 1)          # self-raised only: not a delegator
        self.assertNotIn("9876543210", out["oldest_per_person"][0]["task"])
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))
        self.assertTrue({"stacked", "line", "hbar"} <= set(self.chart_types()))
        sql = next(q for q in db.queries if "rp_open" in q and "rp_opened" not in q)
        self.assertIn("d.status IN ('Pending','Revision')", sql)
        opened = next(q for q in db.queries if "rp_opened" in q)
        self.assertIn("Created due to shift outside week", opened)

    def test_non_full_limited_to_scope(self):
        who = scope("AR000143", "HOD", codes=["AR000143", "AR000500"])
        out, _, db = self.run_tool(who, deleg_routes(), {"scope_filter": "company"})
        self.assertEqual(out["coverage"], "you and your team")
        for marker in ("rp_open", "rp_given", "rp_opened", "rp_closed"):
            sql = next(q for q in db.queries if marker in q)
            self.assertIn("IN ('AR000143','AR000500')", sql, marker)

    def test_department_filter(self):
        routes = {"department like": [{"Emp_Code": "AR000500"}], **deleg_routes()}
        out, _, db = self.run_tool(FULL, routes, {"scope_filter": "department civil"})
        self.assertEqual(out["coverage"], "department Civil")
        self.assertIn("IN ('AR000500')", next(q for q in db.queries if "rp_given" in q))

    def test_empty(self):
        out, st, _ = self.run_tool(FULL, deleg_routes(empty=True))
        self.assertEqual(out["totals"]["open"], 0)
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))


SBM = [{"booking_no": 1, "booking_date": date(2026, 9, 5), "month_of_booking": "2026-09", "cancelled_at": None,
        "flat_id": "T5 1A", "name_key": "k1", "total_considration": 1.0e7, "bldg": 5},
       {"booking_no": 2, "booking_date": date(2026, 10, 7), "month_of_booking": "2026-10",
        "cancelled_at": datetime(2026, 11, 20), "flat_id": "T5 2A", "name_key": "k2", "total_considration": 2.0e7,
        "bldg": 5},
       {"booking_no": 3, "booking_date": date(2026, 11, 9), "month_of_booking": "2026-11", "cancelled_at": None,
        "flat_id": "T6 3B", "name_key": "k3", "total_considration": 1.5e7, "bldg": 6},
       {"booking_no": 4, "booking_date": date(2026, 11, 10), "month_of_booking": "2026-11",
        "cancelled_at": datetime(2026, 11, 12), "flat_id": "T6 4B", "name_key": "k4", "total_considration": 1e7,
        "bldg": 6}]
BC = [{"id": 1, "booking_no": 2, "booking_date": date(2026, 10, 7), "cancellation_date": date(2026, 11, 20),
       "cancellation_status": "Cancellation Before Agreement", "cancellation_type": "", "tower": 5,
       "flat_id": "T5 2A", "name_key": "k2", "month_of_booking": "2026-10", "total_consideration": 2e7},
      {"id": 2, "booking_no": 4, "booking_date": date(2026, 11, 10), "cancellation_date": date(2026, 11, 12),
       "cancellation_status": "ERP Issue", "cancellation_type": "", "tower": 6, "flat_id": "T6 4B",
       "name_key": "k4", "month_of_booking": "2026-11", "total_consideration": 1e7}]


def sales_routes(empty=False):
    if empty:
        return {}
    return {"collection_receipts": [{"y": 2026, "m": 11, "amt": 3.0e7}],
            "sales_collection_fms.tasks": [{"m": "2026-11", "rp_demands": 12, "amt": 4.0e7}],
            "rp_agr": [{"bm": "2026-09", "am": "2026-10", "rp_agr": 1}, {"bm": "2026-11", "am": None, "rp_agr": 1}],
            "group by status": [{"status": "Unsold", "n": 100}, {"status": "Sold", "n": 300},
                                {"status": "Not Open for Sale", "n": 20}]}


class SalesTrend(Base):
    def run_tool(self, who, routes, args=None, loaded=(SBM, BC)):
        db = FakeDB(routes)
        st = new_state()
        with patch_all(db), mock.patch.object(sr, "_rpt_rec_load", lambda: ([dict(r) for r in loaded[0]],
                                                                            [dict(r) for r in loaded[1]])):
            out = m.run(who, PHONE, "report_sales_trend", args or {"months": 4}, st)
        return out, st, db

    def test_refused_outside_reports_list(self):
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(STRANGER, sales_routes())
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(FULL, sales_routes())          # the portal's list decides, not full access
        with patch_all(FakeDB()):
            names = {t["name"] for t in features.tools_for(STRANGER)}
        self.assertNotIn("report_sales_trend", names)
        self.assertIn("report_fms_performance", names)

    def test_other_project_refused(self):
        with self.assertRaises(tasks.ScopeError):
            self.run_tool(SALES, sales_routes(), {"project": "Triveni"})

    def test_trend(self):
        out, st, _ = self.run_tool(SALES, sales_routes())
        mon = {r["month"]: r for r in out["monthly"]}
        self.assertEqual([r["month"] for r in out["monthly"]], ["Sep 26", "Oct 26", "Nov 26", "Dec 26"])
        self.assertEqual(mon["Nov 26"]["bookings_made"], 1)           # ERP-issue booking dropped
        self.assertEqual(mon["Oct 26"]["bookings_standing"], 0)       # cancelled since
        self.assertEqual(mon["Nov 26"]["cancelled"], 1)
        self.assertEqual(mon["Nov 26"]["collections_cr"], 3.0)
        self.assertEqual(mon["Nov 26"]["demand_cr"], 4.0)
        self.assertEqual(mon["Sep 26"]["agreement_pending"], 1)
        self.assertEqual(mon["Oct 26"]["agreement_pending"], 0)
        self.assertEqual(mon["Nov 26"]["agreement_pending"], 1)
        # stock today 120; end Oct = 120 + 1 booking after (Nov) - 1 cancellation after (Nov) = 120
        self.assertEqual(mon["Dec 26"]["inventory_left"], 120)
        self.assertEqual(mon["Sep 26"]["inventory_left"], 120 + 2 - 1)
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))
        self.assertTrue({"line", "bar", "stacked", "pie"} <= set(self.chart_types()))

    def test_empty(self):
        out, st, _ = self.run_tool(SALES, sales_routes(empty=True), loaded=([], []))
        self.assertTrue(out["findings"])
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))


class Contract(unittest.TestCase):
    def test_unique_tool_names(self):
        with patch_all(FakeDB()):
            names = Counter(t["name"] for mod in features.modules() for t in mod.TOOLS)
        for n in ("report_fms_performance", "report_delegation_health", "report_sales_trend"):
            self.assertEqual(names[n], 1)
        self.assertEqual(m.ACTIONS, {})


if __name__ == "__main__":
    unittest.main()
