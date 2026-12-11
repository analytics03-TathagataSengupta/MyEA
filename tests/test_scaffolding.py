import unittest
from datetime import date, datetime
from unittest import mock

import features
import tasks
from features import scaffolding as F
from tests.fake import FakeDB, new_state, patch_all, scope

JPEG = b"\xff\xd8\xff" + b"0" * 100

ROW = {"task_id": 30, "issue_to": "Plot A Serampore", "department": "Civil", "location_of_use": "Sangam Tower 10",
       "date_of_return_of_materials": "2026-12-20", "materials_name": "Base Jack", "quantity": "10", "unit": "Nos",
       "current_stage": "APPROVAL", "status": "Submitted", "created_at": "2026-12-11 10:00:00",
       "created_emp_id": "AR000143", "hod_emp_code": "AR000071", "approved_by_emp_code": None, "issue_qty": None,
       "step2_timestamp": None, "step3_timestamp": None, "step3_remarks": None, "step4_RECEIVED_QTY": None,
       "step4_RECEIVED_DATE": None, "merge_stock": None, "repair_required": None, "painting_required": None,
       "scrap_material": None, "merge_status": None, "raised_by": "Test Person", "approved_by_name": None,
       "hod_name": "HOD"}


def routes(row=None):
    return {"FROM requisition_issue.holidays": [{"holiday_date": date(2026, 1, 23)}],
            "FROM requisition_issue.dropdown_master": [
                {"issue_to": "Plot A Serampore", "department": "Civil", "location_of_use": "Sangam Tower 10",
                 "materials_name": "Old", "unit": "Bag,Box"}],
            "FROM requisition_issue.material_stock_opening": [
                {"materials_name": "Base Jack", "opening_qty": "941", "as_of": "2026-11-24"}],
            "employee_master e JOIN": [{"c": "AR000071", "n": "Tanmoy Mondal"}],
            "FROM requisition_issue.tasks": [row or ROW]}


class ScaffoldingTests(unittest.TestCase):
    def test_listed_and_vendored_rules(self):
        self.assertIn("scaffolding", [m.NAME for m in features.modules()])
        self.assertEqual(F.S.SCAFF_APPROVERS, {"AR001635", "AR000345", "AR002251"})
        self.assertEqual(F.S.TAT_HOURS, 8.5)

    def test_tool_access(self):
        names = lambda s: {t["name"] for t in features.tools_for(s)}  # noqa: E731
        other, appr = names(scope("AR000143")), names(scope("AR001635"))
        self.assertIn("prepare_scaffolding_requisition", other)
        self.assertNotIn("prepare_scaffolding_approval", other)
        self.assertNotIn("prepare_scaffolding_issue", other)
        self.assertIn("prepare_scaffolding_receive", appr)
        # an approver code held as an alias counts
        s = scope("AR000999"); s.me["aliases"] = ["AR000345"]
        self.assertTrue(F._is_approver(s))
        with self.assertRaises(tasks.ScopeError):
            features.run_tool(scope("AR000143"), "91", "prepare_scaffolding_approval",
                              {"task_id": 30, "decision": "approve"}, new_state())

    def test_list_shape_and_deadline(self):
        with patch_all(FakeDB(routes())):
            out = F.run(scope("AR000143"), "91", "scaffolding_list", {"mine": True}, new_state())
        r = out["requisitions"][0]
        self.assertEqual(r["stage"], "APPROVAL")
        self.assertEqual(r["deadline"], "11 Dec 2026 18:30")       # 10:00 + 8.5 working hours
        self.assertEqual(out["counts"]["Pending Approval"], 1)

    def test_stock(self):
        rows = [{"m": "Base Jack", "created_at": "2026-12-01 10:00:00", "loc": "Sangam Tower 10", "iss": "10",
                 "rec": "4", "mrg": "1", "rep": "0", "pai": "0", "scr": "0", "okq": "0"}]
        db = FakeDB({"material_stock_opening": [{"materials_name": "Base Jack", "opening_qty": "941",
                                                 "as_of": "2026-11-24"}],
                     "FROM requisition_issue.tasks": rows})
        with patch_all(db):
            out = F.run(scope("AR000143"), "91", "scaffolding_stock", {}, new_state())
        s = out["stock"][0]
        self.assertEqual((s["issued"], s["on_site"], s["good"], s["available"]), (10, 6, 3, 934))
        self.assertEqual(out["out_on_site_by_location"][0]["materials"][0]["qty"], 6)

    def test_create_proposes_and_inserts(self):
        db = FakeDB(routes())
        with patch_all(db) as sent:
            out = F.run(scope("AR000143"), "91", "prepare_scaffolding_requisition", {
                "issue_to": "plot a", "department": "civil", "hod": "Tanmoy", "location_of_use": "tower 10",
                "return_date": "2026-12-20", "items": [{"material": "base jack", "qty": 4, "unit": "nos"}]},
                new_state())
            self.assertEqual(out["status"], "awaiting_confirmation")
            p = sent["store"]["pending.91"]
            self.assertEqual(p["action"], "feat:scaffolding:create")
            self.assertEqual(p["params"]["items"], [{"material": "Base Jack", "qty": 4, "unit": "Nos"}])
            msg = features.execute(p["action"], p["params"], p["actor"], "91")
        ins = [w for w in db.writes if w[0].startswith("INSERT INTO requisition_issue.tasks")][0]
        self.assertIn("'APPROVAL','Submitted'", ins[0])
        self.assertEqual(ins[1][0:8], ("Plot A Serampore", "Civil", "AR000071", "Sangam Tower 10", "2026-12-20",
                                       "Base Jack", 4, "Nos"))
        self.assertEqual(ins[1][8], "AR000143")
        self.assertIn("pending approval", msg)

    def test_create_refuses_unknown_values(self):
        with patch_all(FakeDB(routes())):
            with self.assertRaises(tasks.ScopeError):
                F.run(scope("AR000143"), "91", "prepare_scaffolding_requisition", {
                    "issue_to": "nobody", "department": "civil", "hod": "AR000071", "location_of_use": "tower 10",
                    "return_date": "2026-12-20", "items": [{"material": "base jack", "qty": 4, "unit": "nos"}]},
                    new_state())

    def test_approve_rechecks_permission_and_stage(self):
        db = FakeDB(routes())
        with patch_all(db) as sent:
            F.run(scope("AR001635"), "91", "prepare_scaffolding_approval",
                  {"task_id": 30, "decision": "approve"}, new_state())
            p = sent["store"]["pending.91"]
            self.assertEqual(p["actor"], "AR001635")
            features.execute(p["action"], p["params"], p["actor"], "91")
            sqls = [w[0] for w in db.writes]
            self.assertTrue(any("FOR UPDATE" in s for s in sqls))
            self.assertTrue(any("SET current_stage='ISSUE', status='Approved'" in s for s in sqls))
            self.assertTrue(any("INSERT INTO requisition_issue.task_updates" in s for s in sqls))
            import writes
            with self.assertRaises(writes.WriteError):
                features.execute(p["action"], p["params"], "AR000143", "91")
        moved = FakeDB(routes(dict(ROW, current_stage="ISSUE", approved_by_emp_code="AR001635")))
        with patch_all(moved):
            import writes
            with self.assertRaises(writes.WriteError):
                F._exec_approve({"id": 30, "decision": "approve"}, "AR001635", "91")

    def test_issue_needs_photo_and_writes_like_portal(self):
        row = dict(ROW, current_stage="ISSUE", status="Approved", approved_by_emp_code="AR001635",
                   step3_timestamp="2026-12-11 10:00:00")
        db = FakeDB(routes(row))
        with patch_all(db) as sent, mock.patch("actions._media", return_value=None):
            with self.assertRaises(tasks.ScopeError):
                F.run(scope("AR001635"), "91", "prepare_scaffolding_issue", {"task_id": 30, "qty": 4}, new_state())
        puts = []
        with patch_all(db) as sent, mock.patch("actions._media", return_value={"msg": {}}), \
                mock.patch("whatsapp.download_media", return_value=(JPEG, "image/jpeg")), \
                mock.patch.object(F, "_s3_put", lambda path, data, ct: puts.append((path, ct))):
            with self.assertRaises(tasks.ScopeError):
                F.run(scope("AR001635"), "91", "prepare_scaffolding_issue", {"task_id": 30, "qty": 11}, new_state())
            F.run(scope("AR001635"), "91", "prepare_scaffolding_issue", {"task_id": 30, "qty": 4}, new_state())
            p = sent["store"]["pending.91"]
            msg = features.execute(p["action"], p["params"], p["actor"], "91")
        sqls = [w for w in db.writes]
        upd = [w for w in sqls if w[0].startswith("UPDATE requisition_issue.tasks SET issue_qty")][0]
        self.assertEqual(upd[1][0], 4)
        self.assertNotIn("current_stage='RECEIVE'", upd[0])          # part issue stays at ISSUE
        self.assertTrue(any("material_stock_photo" in w[0] and w[1][7] == "ISSUE" for w in sqls))
        self.assertTrue(puts[0][0].startswith("uploads/scaffolding_stock/") and puts[0][0].endswith(".jpg"))
        self.assertIn("6 still to issue", msg)

    def test_issue_rejects_non_photo(self):
        row = dict(ROW, current_stage="ISSUE", approved_by_emp_code="AR001635")
        import writes
        with patch_all(FakeDB(routes(row))), mock.patch("actions._media", return_value={"msg": {}}), \
                mock.patch("whatsapp.download_media", return_value=(b"%PDF-1.4", "application/pdf")):
            with self.assertRaises(writes.WriteError):
                F._exec_issue({"id": 30, "qty": 4}, "AR001635", "91")

    def test_receive_moves_to_merge(self):
        row = dict(ROW, current_stage="RECEIVE", status="Issued", approved_by_emp_code="AR001635", issue_qty="10",
                   step2_timestamp="11-12-2026 12:00:00 (10)")
        db = FakeDB(routes(row))
        with patch_all(db), mock.patch("actions._media", return_value={"msg": {}}), \
                mock.patch("whatsapp.download_media", return_value=(JPEG, "image/jpeg")), \
                mock.patch.object(F, "_s3_put", lambda *a: None):
            msg = F._exec_receive({"id": 30, "qty": 10}, "AR001635", "91")
        stage = [w for w in db.writes if "SET current_stage=%s" in w[0]][0]
        self.assertEqual(stage[1][:2], ("MERGE", "In merge stock"))
        rec = [w for w in db.writes if "step4_RECEIVED_QTY=%s" in w[0]][0]
        self.assertEqual((rec[1][0], rec[1][3]), (10, 10))
        self.assertIn("received into Merge Stock", msg)
        import writes
        with patch_all(db), self.assertRaises(writes.WriteError):
            F._exec_receive({"id": 30, "qty": 1}, "AR000143", "91")


if __name__ == "__main__":
    unittest.main()
