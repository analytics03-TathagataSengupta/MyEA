import unittest

import features
import tasks
from features import vendor_scorecard as V
from tests.fake import FakeDB, new_state, patch_all, scope

FULL = dict(all_access=True)

CANDS = [{"src": "work_order", "name": "ABC Infrastructure Pvt Ltd", "n": 3},
         {"src": "gate", "name": "ABC INFRASTRUCTURE PVT. LTD.", "n": 5},
         {"src": "qsh", "name": "ABC Infrastructure", "n": 2},
         {"src": "gate", "name": "XYZ Traders", "n": 1}]

WO = [{"task_id": 11, "task_name": "Shuttering T3", "wo_heading": "Shuttering work Tower 3", "wo_number": "WO/26/101",
       "contractor_name": "ABC Infrastructure Pvt Ltd", "project": "THE CURVE", "current_stage": "P14",
       "status": "Pending", "planned_end_time": "2020-01-01 10:00:00", "created_at": "2026-10-01 10:00:00",
       "is_view": 1, "doer": "Sayan Das"},
      {"task_id": 12, "task_name": "Amendment shuttering", "wo_heading": "AMENDMENT - shuttering T3",
       "wo_number": "WO/26/101A", "contractor_name": "ABC Infrastructure Pvt Ltd", "project": "THE CURVE",
       "current_stage": "STOP", "status": "Completed", "planned_end_time": None,
       "created_at": "2026-11-01 10:00:00", "is_view": 1, "doer": None}]

BILLS = [
    # BWMS bill, still at Accounts, overdue -> stuck
    {"transaction_id": 7000000000000123, "token_id": None, "token_type": "BWMS Civil Bill", "project": "THE CURVE",
     "token_created_date": "2026-11-01 10:00:00", "tdate": "2026-11-20 10:00:00",
     "token_name": "ABC Infrastructure Pvt Ltd · Bill 55 · Rs 1,20,000", "bill_desc": "BW-55\n",
     "stage": "Accounts", "planned_time": "2026-11-22 18:30:00", "actual_time": None,
     "status_description": "Active", "is_open": 1},
    # ERP token, finished 10 days after creation
    {"transaction_id": 991, "token_id": 4455, "token_type": "RA Bill", "project": "THE CURVE",
     "token_created_date": "2026-10-01 10:00:00", "tdate": "2026-10-05 10:00:00",
     "token_name": "ABC INFRASTRUCTURE", "bill_desc": "26-27/548", "stage": "Audit",
     "planned_time": "2026-10-06 18:30:00", "actual_time": "2026-10-11 10:00:00",
     "status_description": "Done", "is_open": 0},
    # someone else's bill that only shares a word
    {"transaction_id": 992, "token_id": 4456, "token_type": "RA Bill", "project": "THE CURVE",
     "token_created_date": "2026-10-01 10:00:00", "tdate": "2026-10-05 10:00:00",
     "token_name": "ABCD INFRASTRUCTURE", "bill_desc": "1", "stage": "Audit", "planned_time": None,
     "actual_time": None, "status_description": "Pending", "is_open": 1},
]

GATE = [{"task_id": 501, "project": "THE CURVE", "vendor_name": "ABC INFRASTRUCTURE PVT. LTD.", "materials": "Ply",
         "timestamp": "2026-11-02 09:00:00", "gate_in_stamp_time": "2026-11-02 09:00:00", "qc_status": "Rejected",
         "qc_datetime": "2026-11-02 11:00:00", "po_no": "PO-77", "grn_id": None, "date_time6": None,
         "deficiency": "Wet ply", "reason": None},
        {"task_id": 502, "project": "THE CURVE", "vendor_name": "ABC INFRASTRUCTURE PVT. LTD.", "materials": "Ply",
         "timestamp": "2026-11-05 09:00:00", "gate_in_stamp_time": "2026-11-05 09:00:00", "qc_status": "Accepted",
         "qc_datetime": "2026-11-05 11:00:00", "po_no": "PO-77", "grn_id": "G1", "date_time6": "2026-11-06 10:00:00",
         "deficiency": None, "reason": None}]

PURCHASE = [{"task_id": 3848, "po_no": "PO-77", "material_name": "PLY 12MM", "project": "THE CURVE",
             "current_stage": "PD3", "status": "Pending", "po_delivery_date": "2026-11-01",
             "po_revised_delivery_date": None, "planned_end_time": None, "is_view": 1}]

QSH = [{"id": 9, "type": "Safety", "plot": "THE CURVE", "tower": "T3", "contractor_name": "ABC Infrastructure",
        "observation_date": "2026-11-03", "final_approval": None, "actual_date": None, "round_no": 2},
       {"id": 10, "type": "Quality", "plot": "THE CURVE", "tower": "T3", "contractor_name": "ABC Infrastructure",
        "observation_date": "2026-11-04", "final_approval": "Approved", "actual_date": "2026-11-05", "round_no": 1}]


def routes(**over):
    r = {"AS src,": CANDS,
         "alcovedb_2024.fms_step": [{"fms_key": "wo_new_amendment_requisition_all_project", "step_code": "P14",
                                     "title": "IS WO APPROVED IN ERP?"}],
         "FROM fms_new_vendor_registration_2026.tasks": [],
         "FROM fms_new_contractor_registration_2026.tasks": [
             {"name": "ABC Infrastructure Pvt Ltd", "contractor_category": "Civil", "contractor_type": "Labour",
              "deals_in": "Shuttering", "current_stage": "STOP", "status": "Completed",
              "created_at": "2026-04-01 10:00:00", "is_view": 1}],
         "fms_amendment_requisition_all_project.task_updates": [{"task_id": 11, "from_stage": "P12", "n": 2}],
         "FROM fms_amendment_requisition_all_project.tasks": WO,
         "FROM fms_amendment_requisition_new_kolkata.tasks": [],
         "bill_erp_data.task_updates t": BILLS,
         "gate_in_out.gate_in_out g": GATE,
         "fms_purchase_26.tasks": PURCHASE,
         "qsh.qsh q": QSH}
    r.update(over)
    return r


class AccessTests(unittest.TestCase):
    def test_listed_and_read_only(self):
        self.assertIn("vendor_scorecard", [m.NAME for m in features.modules()])
        self.assertEqual(V.ACTIONS, {})

    def test_tools_only_for_full_access_and_all_access_admins(self):
        with patch_all(FakeDB()):
            names = lambda s: {t["name"] for t in features.tools_for(s)}  # noqa: E731
            self.assertNotIn("vendor_scorecard", names(scope("AR000143")))
            self.assertIn("vendor_scorecard", names(scope("AR000143", **FULL)))
            self.assertIn("vendor_compare", names(scope("AR000367")))      # FMS_VIEW_CANCEL_ONLY

    def test_refused_at_call_time(self):
        with patch_all(FakeDB(routes())):
            with self.assertRaises(tasks.ScopeError):
                features.run_tool(scope("AR000143"), "91", "vendor_scorecard", {"name": "ABC"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                V.run(scope("AR000143"), "91", "vendor_compare", {"trade": "ply"}, new_state())


class ScorecardTests(unittest.TestCase):
    def setUp(self):
        V._cache.clear()
        V._refused.clear()

    def run_card(self, db, **args):
        with patch_all(db):
            return V.run(scope("AR000143", **FULL), "91", "vendor_scorecard", {"name": "ABC Infra", **args},
                         new_state())

    def test_full_scorecard(self):
        db = FakeDB(routes())
        out = self.run_card(db)
        self.assertEqual(out["vendor"].upper().split()[:2], ["ABC", "INFRASTRUCTURE"])
        self.assertEqual(len(out["matched_spellings"]), 3)
        self.assertNotIn("also_similar_names", out)              # XYZ Traders is not close
        reg = out["registration"][0]
        self.assertEqual((reg["as"], reg["registration"]), ("Contractor", "Registered"))
        wo = out["work_orders"]
        self.assertEqual((wo["count"], wo["open"], wo["completed"], wo["amendment_by_heading"]), (2, 1, 1, 1))
        self.assertEqual(wo["overdue_open_steps"], 1)
        self.assertEqual(wo["overdue"][0]["step"], "P14 IS WO APPROVED IN ERP?")
        self.assertEqual(wo["check_step_returns"], 2)
        self.assertEqual(wo["value"], "not stored on Intrasite")
        b = out["bills"]
        self.assertEqual(b["bills"], 2)                       # ABCD INFRASTRUCTURE is not ABC's
        self.assertEqual(b["value_bwms"], 120000)
        self.assertEqual(b["stuck_count"], 1)
        self.assertEqual(b["stuck"][0]["at"], "Accounts")
        self.assertEqual(b["open_by_stage"], {"Accounts": 1})
        self.assertEqual(b["avg_days_token_to_complete"], 10.0)
        d = out["deliveries"]
        self.assertEqual((d["gate_entries"], d["qc_rejected"], d["qc_rejection_pct"]), (2, 1, 50.0))
        self.assertEqual(d["rejected"][0]["reason"], "Wet ply")
        self.assertEqual(d["po_nos"], ["PO-77"])
        po = out["purchase_orders"]
        self.assertEqual((po["found_in_purchase_fms"], po["delivery_overdue"]), (1, 1))
        q = out["qsh_observations"]
        self.assertEqual((q["observations"], q["open"], q["closed"], q["reopened"]), (2, 1, 1, 1))
        self.assertTrue(out["not_linkable"])
        for sql in db.queries:
            self.assertNotIn("REPLACE(", sql)                 # the MCP server refuses REPLACE
            self.assertNotIn("INFORMATION_SCHEMA", sql.upper())
        # personal / bank fields are never selected from the registration masters
        reg_sql = " ".join(x for x in db.queries if "registration_2026.tasks WHERE CONVERT(" in x)
        for f in ("mobile", "email", "address", "pan", "gst_no", "account_number", "bank_name"):
            self.assertNotIn(f, reg_sql.lower())

    def test_ambiguous_name_asks_back(self):
        db = FakeDB(routes(**{"AS src,": [{"src": "work_order", "name": "Sharma Builders", "n": 4},
                                          {"src": "gate", "name": "Sharma Enterprise", "n": 6}]}))
        db.routes = {"AS src,": db.routes.pop("AS src,"), **db.routes}
        with patch_all(db):
            out = V.run(scope("AR000143", **FULL), "91", "vendor_scorecard", {"name": "Sharma"}, new_state())
        self.assertTrue(out["ambiguous"])
        self.assertEqual({c["name"] for c in out["candidates"]}, {"Sharma Builders", "Sharma Enterprise"})
        self.assertFalse(any("gate_in_out.gate_in_out g" in q for q in db.queries))   # nothing read yet

    def test_typo_still_matches(self):
        with patch_all(FakeDB(routes())):
            status, res = V.resolve("ABC Infrastucture")
        self.assertEqual(status, "ok")
        self.assertEqual(res["key"], "ABC INFRASTRUCTURE")

    def test_unknown_name(self):
        with patch_all(FakeDB(routes(**{"AS src,": []}))):
            with self.assertRaises(tasks.ScopeError):
                V.resolve("Nobody Such")

    def test_unreadable_source_does_not_sink_card(self):
        def denied(sql):
            raise RuntimeError("You do not have access to 'bill_erp_data.task_updates'.")
        db = FakeDB(routes(**{"bill_erp_data.task_updates t": denied}))
        out = self.run_card(db)
        self.assertIn("_error", out["bills"])
        self.assertIn("not readable", out["bills"]["_error"])
        self.assertEqual(out["work_orders"]["count"], 2)

    def test_refused_source_skipped_and_remembered(self):
        V._refused.clear()

        def cand(sql):
            if "qsh.qsh" in sql and "UNION ALL" in sql:
                raise RuntimeError("You do not have access to 'qsh.qsh'.")
            if "qsh.qsh" in sql:
                raise RuntimeError("You do not have access to 'qsh.qsh'.")
            return CANDS[:2]
        db = FakeDB(routes(**{"AS src,": cand}))
        db.routes = {"AS src,": cand, **db.routes}
        with patch_all(db):
            status, res = V.resolve("ABC Infra")
            self.assertEqual(status, "ok")
            self.assertEqual(res["skipped_sources"], ["qsh.qsh"])
            n = len(db.queries)
            V.resolve("ABC Infra")
        self.assertEqual(len(db.queries) - n, 1)               # one UNION, without qsh
        self.assertNotIn("qsh.qsh", db.queries[-1])
        V._refused.clear()

    def test_literals_escaped(self):
        self.assertEqual(V._s("O'Brien \\ x"), "'O''Brien \\\\ x'")
        self.assertEqual(V._key("M/s. ABC Infra Pvt. Ltd."), "ABC INFRA")

    def test_project_and_period_filters(self):
        db = FakeDB(routes())
        self.run_card(db, project="Curve", period="last_90_days")
        q = [x for x in db.queries if "gate_in_out.gate_in_out g" in x][0]
        self.assertIn("LIKE '%Curve%'", q)
        self.assertIn("BETWEEN", q)


class CompareTests(unittest.TestCase):
    def setUp(self):
        V._cache.clear()

    def test_compare_named(self):
        cands = CANDS + [{"src": "gate", "name": "XYZ Traders", "n": 1}]

        def cand(sql):
            return [c for c in cands if ("XYZ" in sql) == ("XYZ" in c["name"].upper())]
        gate = GATE + [dict(GATE[1], task_id=503, vendor_name="XYZ Traders", qc_status="Accepted")]
        db = FakeDB(routes(**{"AS src,": cand, "gate_in_out.gate_in_out g": gate}))
        db.routes = {"AS src,": cand, **db.routes}
        state = new_state()
        with patch_all(db):
            out = V.run(scope("AR000143", **FULL), "91", "vendor_compare", {"names": ["ABC Infra", "XYZ Traders"]},
                        state)
        self.assertEqual(len(out["ranking"]), 2)
        self.assertEqual(out["ranking"][0]["vendor"], "XYZ Traders")    # 0 % QC rejection vs 50 %
        self.assertTrue(state["last_table"]["rows"])
        self.assertEqual(sum(1 for q in db.queries if "gate_in_out.gate_in_out g" in q), 1)  # one batched read

    def test_compare_by_trade(self):
        trade = [{"name": "ABC Infrastructure Pvt Ltd", "n": 5}, {"name": "XYZ Traders", "n": 2}]
        db = FakeDB(routes(**{"materials": trade}))
        db.routes = {"LIKE '%PLY%'": trade, **db.routes}
        with patch_all(db):
            out = V.run(scope("AR000143", **FULL), "91", "vendor_compare", {"trade": "ply"}, new_state())
        self.assertEqual({r["vendor"] for r in out["ranking"]}, {"ABC Infrastructure Pvt Ltd", "XYZ Traders"})

    def test_compare_needs_two(self):
        with patch_all(FakeDB(routes())):
            with self.assertRaises(tasks.ScopeError):
                V.run(scope("AR000143", **FULL), "91", "vendor_compare", {"names": ["ABC Infra"]}, new_state())
            with self.assertRaises(tasks.ScopeError):
                V.run(scope("AR000143", **FULL), "91", "vendor_compare", {}, new_state())


if __name__ == "__main__":
    unittest.main()
