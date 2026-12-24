import unittest
from unittest import mock

import features
import tasks
from features import purchase as P
from tests.fake import FakeDB, new_state, patch_all, scope

TASK = {"task_id": 3848, "task_name": "RAM", "material_name": "DESKTOP RAM", "material_category": "Computer",
        "project": "THE CURVE", "total_approved_qty": "1.00", "total_modified_qty": None, "unit": "Nos",
        "requisition_ids": "1157740", "requisition_no": "1157740", "approval_date": "2026-12-11",
        "approval_date_all": "2026-12-11", "requirement_date": "2026-12-12", "current_stage": "P4A",
        "status": "Pending", "planned_end_time": "2020-01-01 10:00:00", "actual_emp_code": "AR001716",
        "pool": "AR000326,AR001716", "created_emp_code": "SYSTEM", "po_no": None, "csq_no": None,
        "po_delivery_date": None, "po_revised_delivery_date": None, "created_at": "2026-12-11 10:19:14",
        "is_view": 1, "doer_name": "Susmita Ghosh"}


def routes(**extra):
    r = {"FROM alcovedb_2024.fms_definition_access": [{"emp_code": "AR000979"}],
         "FROM alcovedb_2024.fms_definition": [{"fms_id": 20, "current_version": 2}],
         "FROM alcovedb_2024.fms_access": [{"emp_code": "AR000367"}],
         "FROM alcovedb_2024.fms_step": [{"step_code": "P4A", "title": "GENERATE CSQ"}],
         "GROUP BY task_id, to_stage": [{"task_id": 3848, "to_stage": "P4A", "t": "2026-12-11 11:54:19"}],
         "FROM fms_purchase_26.task_updates": [{"from_stage": "P2", "to_stage": "P3", "decision": "No",
                                                "remark": "no", "actual_time": "2026-12-11 10:21:00",
                                                "by_name": "Sunayana Kotal"}],
         "FROM fms_purchase_26.requisitions": [{"requisition_id": "1157740", "material_name": "DESKTOP RAM",
                                                "project": "THE CURVE", "approved_qty": "1", "is_view": 1}],
         "FROM fms_purchase_26.purchase_dashboard": [{"status": "PO Pending", "allocate_to": "AR001716",
                                                      "allocate_name": "Susmita Ghosh"}],
         "FROM fms_purchase_26.tasks": [TASK]}
    r.update(extra)
    return r


class PurchaseTests(unittest.TestCase):
    def setUp(self):
        P._cache.clear()

    def test_status_open_to_everyone(self):
        # owner, 24-Dec-2026: any task / bill / workflow status, anyone may ask
        self.assertTrue(P.can_view_all(scope("AR001716")))

    def test_listed(self):
        self.assertIn("purchase", [m.NAME for m in features.modules()])
        self.assertEqual(P.ACTIONS, {})

    def test_view_all_sees_everything_no_filter(self):
        db = FakeDB(routes())
        with patch_all(db):
            out = P.run(scope("AR000326"), "91", "purchase_list", {}, new_state())
        q = [x for x in db.queries if "FROM fms_purchase_26.tasks t" in x][0]
        self.assertNotIn("emp_hod", q)                       # indent dashboard user: everything
        self.assertEqual(out["tasks"][0]["current_step"], "P4A GENERATE CSQ")
        self.assertEqual(out["tasks"][0]["with"], "Susmita Ghosh")
        self.assertIn("overdue_by", out["tasks"][0])
        self.assertIn("Construction ERP", out["note"])

    @mock.patch.object(P, "STATUS_OPEN", False)   # the portal's own rule, still kept
    def test_engine_viewer_from_db_sees_all(self):
        db = FakeDB(routes())
        with patch_all(db):
            self.assertTrue(P.can_view_all(scope("AR000979")))
            self.assertFalse(P.can_view_all(scope("AR000143")))

    @mock.patch.object(P, "STATUS_OPEN", False)   # the portal's own rule, still kept
    def test_others_get_involved_filter(self):
        db = FakeDB(routes())
        with patch_all(db):
            P.run(scope("AR001716"), "91", "purchase_list", {"project": "curve", "stage": "purchase"}, new_state())
        q = [x for x in db.queries if "FROM fms_purchase_26.tasks t" in x][0]
        for frag in ("UPPER(TRIM(t.actual_emp_code)) IN ('AR001716')", "LOCATE('AR001716'",
                     "t.created_emp_code", "alcovedb_2024.emp_hod(t.actual_emp_code)",
                     "t.project LIKE '%curve%'", "'P4A'"):
            self.assertIn(frag, q)
        self.assertNotIn("REPLACE(", q)                      # the MCP server refuses REPLACE

    def test_indent_status_shape(self):
        db = FakeDB(routes())
        with patch_all(db):
            out = P.run(scope("AR000326"), "91", "purchase_indent_status", {"ref": "1157740"}, new_state())
        self.assertEqual(out["tasks"][0]["task_id"], 3848)
        self.assertEqual(out["tasks"][0]["history"][0]["by"], "Sunayana Kotal")
        self.assertEqual(out["indent"]["dashboard_status"], "PO Pending")
        self.assertTrue(any("FIND_IN_SET('1157740'" in x for x in db.queries))

    @mock.patch.object(P, "STATUS_OPEN", False)   # the portal's own rule, still kept
    def test_indent_hidden_from_outsider(self):
        db = FakeDB(routes(**{"FROM fms_purchase_26.tasks t WHERE ( FIND": [],
                              "COUNT(*) AS n FROM fms_purchase_26.tasks": [{"n": 1}],
                              "FROM fms_purchase_26.tasks": []}))
        db.routes = {"COUNT(*) AS n": [{"n": 1}], **db.routes}
        with patch_all(db):
            with self.assertRaises(tasks.ScopeError) as e:
                P.run(scope("AR000143"), "91", "purchase_indent_status", {"ref": "1157740"}, new_state())
        self.assertIn("not one you are involved in", str(e.exception))

    @mock.patch.object(P, "STATUS_OPEN", False)   # the portal's own rule, still kept
    def test_requisition_only_shown_to_allocatee(self):
        db = FakeDB(routes())
        with patch_all(db):
            self.assertIsNone(P._requisition(scope("AR000143"), "1157740", False))
            self.assertEqual(P._requisition(scope("AR001716"), "1157740", False)["allocated_to"], "Susmita Ghosh")

    def test_ind_ref_uses_link_table(self):
        db = FakeDB(routes(**{"erp_purchase_link": [{"task_id": 3570}]}))
        db.routes = {"erp_purchase_link": [{"task_id": 3570}], **db.routes}
        with patch_all(db):
            P.run(scope("AR000326"), "91", "purchase_indent_status", {"ref": "IND-10778"}, new_state())
        self.assertTrue(any("t.task_id IN (3570)" in x for x in db.queries))

    def test_bad_input_refused(self):
        with patch_all(FakeDB(routes())):
            with self.assertRaises(tasks.ScopeError):
                P.run(scope("AR000326"), "91", "purchase_indent_status", {"ref": "x'; drop"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                P.run(scope("AR000326"), "91", "purchase_list", {"stage": "zz"}, new_state())

    def test_literals_are_sanitised(self):
        self.assertEqual(P._like("ce'ment; --"), "'%ce%ment%--%'")


if __name__ == "__main__":
    unittest.main()
