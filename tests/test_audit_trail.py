import json
import unittest
from unittest import mock

import features.audit_trail as m
import features.work_finder as wf
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
DOER = scope("AR000500", "Doer Five")
HOD = scope("AR000900", "Hod Nine")
STRANGER = scope("AR000143", "Asker")
FULL = scope("AR002251", "Admin", all_access=True)

COLS = {"fms_boq_estimation_26": {"task_id", "task_name", "current_stage", "status", "planned_end_time", "project",
                                  "actual_emp_code", "emp_code", "created_emp_code", "created_at", "fms_name",
                                  "is_view", "remark"}}
DEFS = [{"fms_id": 2, "fms_key": "fms_boq", "title": "FMS - PREPARATION OF BOQ", "task_db": "fms_boq_estimation_26",
         "current_version": 1, "status": "live"}]
EMP = {"AR000500": ("Doer Five", "AR000900"), "AR000600": ("Raiser Six", ""), "AR001982": ("PC Desk", ""),
       "AR000700": ("Old Solver", "AR000901"), "AR000900": ("Hod Nine", "")}


def boom(_sql):
    raise RuntimeError("Table doesn't exist")


def emp(sql):
    return [{"Emp_Code": c, "name": n, "HOD_ID": h} for c, (n, h) in EMP.items() if f"'{c}'" in sql]


def fms_routes(**over):
    r = {
        "`fms_boq_estimation_26`.`tasks`": [{
            "db": "fms_boq_estimation_26", "task_id": 602, "task": "BOQ tower 3", "fms": "FMS - PREPARATION OF BOQ",
            "project": "NEW KOLKATA - SANGAM", "status": "Pending", "stage": "P3", "live": 1, "details": None,
            "planned": "2026-12-20 18:00:00", "doer": "AR000500", "pool": "AR000500", "raiser": "AR000600",
            "created": "2026-12-01 10:00:00", "moved": None, "remark": None}],
        "`task_updates`": [
            {"id": 1, "task_id": 602, "from_stage": "P1", "to_stage": "P2", "decision": None, "remark": "ok",
             "actual_time": "2026-12-02 10:00:00", "submit_emp_id": "AR000600", "planned_end_time": "2026-12-10 18:00:00"},
            {"id": 2, "task_id": 602, "from_stage": "P2", "to_stage": "P3", "decision": "Approve", "remark": None,
             "actual_time": "2026-12-04 11:00:00", "submit_emp_id": "AR000500"},
            {"id": 3, "task_id": 602, "update_type": "R1", "next_planned_end_time": "2026-12-20 18:00:00",
             "remark": "vendor late", "updated_by": "AR001982", "updated_at": "2026-12-08 12:00:00"}],
        "`pc_updates`": boom,
        "pc_followup.followups": [
            {"id": 9, "followup_no": 1, "followup_date": "2026-12-20 18:00:00", "current_stage": "P3",
             "remark": "vendor late", "pc_emp_code": "AR001982", "created_at": "2026-12-08 12:00:10", "is_view": 1}],
        "fms_task_cancellations": [],
        "fms_engine_audit": [],
        "fms_access": [],
        "employee_master": emp,
    }
    r.update(over)
    return r


class Base(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(wf, "_columns", lambda: COLS), mock.patch.object(wf, "_defs", lambda: DEFS)):
            p.start()
            self.addCleanup(p.stop)


class FmsTests(Base):
    def test_history_and_dedupe(self):
        db = FakeDB(fms_routes())
        with patch_all(db):
            out = m.run(DOER, PHONE, "audit_task_changes", {"ref": "602", "db": "fms_boq_estimation_26"}, new_state())
        whats = [c["what"] for c in out["changes"]]
        self.assertEqual(whats[0], "Task raised")
        self.assertIn("Step moved (Approve)", whats)
        revs = [c for c in out["changes"] if c["what"].startswith("Deadline revised")]
        self.assertEqual(len(revs), 1)                         # task_updates R1 + followup R1 = one event
        self.assertIn("pc_followup.followups", revs[0]["source"])
        self.assertEqual(revs[0]["by"], "PC Desk")
        self.assertEqual(revs[0]["change"], "10 Dec 2026 18:00 -> 20 Dec 2026 18:00")
        self.assertEqual(revs[0]["remark"], "vendor late")
        moved = next(c for c in out["changes"] if c["what"] == "Step moved (Approve)")
        self.assertEqual((moved["by"], moved["change"]), ("Doer Five", "P2 -> P3"))
        self.assertIn("not_recorded_by_the_portal", out)
        self.assertNotIn("history_sources_missing", out)       # no pc_updates on an engine FMS is normal
        self.assertTrue(all("select" in q.lower() for q in db.queries))

    def test_hod_of_doer_may_see(self):
        with patch_all(FakeDB(fms_routes())):
            out = m.changes(HOD, "602", db="fms_boq_estimation_26")
        self.assertEqual(out["kind"], "FMS")

    def test_stranger_refused(self):
        with patch_all(FakeDB(fms_routes())):
            with self.assertRaises(tasks.ScopeError):
                m.changes(STRANGER, "602", db="fms_boq_estimation_26")

    def test_view_all_list_may_see(self):
        with patch_all(FakeDB(fms_routes(fms_access=[{"ok": 1}]))):
            out = m.changes(STRANGER, "602", db="fms_boq_estimation_26")
        self.assertEqual(out["task_id"], 602)

    def test_cancel_and_missing_source(self):
        db = FakeDB(fms_routes(fms_task_cancellations=[
            {"cancelled_by": "admin", "cancelled_by_emp_code": "AR001982", "cancelled_at": "2026-12-09 10:00:00",
             "remark": "duplicate", "prev_stage": "P3", "prev_status": "Pending"}], **{"`task_updates`": boom}))
        with patch_all(db):
            out = m.changes(FULL, "602", db="fms_boq_estimation_26")
        c = next(x for x in out["changes"] if x["what"] == "Cancelled")
        self.assertEqual((c["by"], c["remark"]), ("PC Desk", "duplicate"))
        self.assertTrue(any("task_updates" in x for x in out["history_sources_missing"]))


class TicketTests(Base):
    def routes(self, **over):
        r = {"alcovedb_2024.support_tickets": [{
                "id": 1234, "raiser_emp_code": "AR000600", "solver_emp_code": "AR000500", "task_name": "Fix pump",
                "status": "Revision", "complete_date": "2026-12-05 18:00:00", "new_complete_date": "2026-12-12 18:00:00",
                "extension_count": 1, "submitted_date": "2026-12-01 09:00:00"}],
             "ticket_solver_log": [{"id": 1, "ticket_id": 1234, "old_solver_emp_code": "AR000700",
                                    "new_solver_emp_code": "AR000500", "changed_by_emp_code": "AR000600",
                                    "changed_at": "2026-12-02 10:00:00"}],
             "ticket_extension_history": [{"id": 1, "ticket_id": 1234, "extension_number": 1,
                                           "new_complete_date": "2026-12-12 18:00:00", "remarks": "parts awaited",
                                           "status": "Revision", "timestamp": "2026-12-05 17:00:00"}],
             "pc_followup.followups": [], "fms_access": [], "employee_master": emp}
        r.update(over)
        return r

    def test_ticket_history(self):
        with patch_all(FakeDB(self.routes())):
            out = m.changes(DOER, "ST-1234")
        sol = next(c for c in out["changes"] if c["what"] == "Solver changed")
        self.assertEqual((sol["by"], sol["change"]), ("Raiser Six", "Old Solver -> Doer Five"))
        ext = next(c for c in out["changes"] if c["what"].startswith("Deadline extended"))
        self.assertEqual(ext["change"], "05 Dec 2026 18:00 -> 12 Dec 2026 18:00")
        self.assertEqual(out["now"]["solver"], "Doer Five")

    def test_past_solver_may_see_stranger_not(self):
        with patch_all(FakeDB(self.routes())):
            self.assertEqual(m.changes(scope("AR000700"), "ST-1234")["task_id"], "ST-1234")
            with self.assertRaises(tasks.ScopeError):
                m.changes(STRANGER, "ST-1234")

    def test_missing_extension_table(self):
        with patch_all(FakeDB(self.routes(ticket_extension_history=boom))):
            out = m.changes(FULL, "ST-1234")
        self.assertTrue(any("ticket_extension_history" in x for x in out["history_sources_missing"]))


class DelegationTests(Base):
    def test_versions_history_cancel(self):
        rows = [
            {"id": 10, "task_id": "DEL-20261201-0001", "emp_code": "AR000700", "task_name": "Site report",
             "status": "Revision", "first_complete_date": "2026-12-03 18:00:00", "second_complete_date": None,
             "third_complete_date": None, "final_complete_date": "2026-12-03 18:00:00", "created_by": "AR000600",
             "created_at": "2026-12-01 10:00:00", "updated_at": None, "reporting_doer_emp_code": "AR000600"},
            {"id": 11, "task_id": "DEL-20261201-0001", "emp_code": "AR000500", "task_name": "Site report",
             "status": "Cancel", "first_complete_date": "2026-12-03 18:00:00", "second_complete_date": "2026-12-06 18:00:00",
             "third_complete_date": None, "final_complete_date": "2026-12-06 18:00:00", "created_by": "AR000600",
             "created_at": "2026-12-04 10:00:00", "updated_at": "2026-12-07 10:00:00", "remarks": "not needed",
             "reporting_doer_emp_code": "AR000600"}]
        hist = [{"id": 1, "delegation_id": 10, "action": "Revision", "old_first_date": "2026-12-03 18:00:00",
                 "new_first_date": "2026-12-03 18:00:00", "old_second_date": None, "new_second_date": "2026-12-06 18:00:00",
                 "changed_by": "AR000600", "remarks": "more time", "created_at": "2026-12-04 10:00:00"}]
        db = FakeDB({"delegation_task_history": hist, "alcovedb_2024.delegation_tasks": rows, "fms_access": [],
                     "employee_master": emp})
        with patch_all(db):
            out = m.changes(scope("AR000700"), "DEL-20261201-0001")       # the earlier doer
        whats = [c["what"] for c in out["changes"]]
        self.assertIn("Doer changed", whats)
        self.assertIn("Second date changed", whats)
        self.assertIn("Cancelled", whats)
        h = next(c for c in out["changes"] if c["what"] == "Revision")
        self.assertIn("second: - -> 06 Dec 2026 18:00", h["change"])
        hq = next(q for q in db.queries if "delegation_task_history" in q)
        self.assertIn("IN (10,11)", hq)


class ChecklistTests(Base):
    def test_reassign_log(self):
        log = [{"id": 1, "action": "REASSIGN", "task_id": 456, "by_emp": "AR000900", "at": "2026-12-05 09:00:00",
                "before_row": json.dumps({"EMP_ID": "AR000700", "task_name": "Daily report", "dates": "2026-12-05"}),
                "after_row": json.dumps({"EMP_ID": "AR000500", "task_name": "Daily report", "dates": "2026-12-05"})}]
        routes = {"checklist_edit_log": log, "alcove_checklist.checklist_data": [
            {"id": 456, "EMP_ID": "AR000500", "task_name": "Daily report", "frequency": "D", "dates": "2026-12-05",
             "actual_date": None, "Action": None}], "pc_followup.followups": [], "fms_access": [],
            "employee_master": emp}
        with patch_all(FakeDB(routes)):
            out = m.changes(DOER, "CL-456")
            with self.assertRaises(tasks.ScopeError):
                m.changes(STRANGER, "456", kind="checklist")
        c = out["changes"][0]
        self.assertEqual((c["what"], c["by"], c["change"]), ("Doer changed: EMP_ID", "Hod Nine", "AR000700 -> AR000500"))


class MomTests(Base):
    def test_revisions_fallback_schema(self):
        routes = {"mom.pc_revision_history": boom,
                  "alcovedb_2024.pc_revision_history": [{"task_id": 52, "task_date": "2026-12-01",
                                                          "revision_date": "2026-12-08", "submitted_by": "Process Coordinator",
                                                          "revision_submit_time": "2026-12-02 10:00:00"}],
                  "from mom.tasks": [{"task_id": 52, "task": "Fix drawings", "task_doer": "AR000500", "emp_code": "AR000500",
                                      "task_date": "2026-12-01", "revision_date": "2026-12-08", "status": "Pending",
                                      "meeting_name": "Weekly", "actual_done_time": None, "is_view": 1}],
                  "pc_followup.followups": [], "fms_access": [], "employee_master": emp}
        with patch_all(FakeDB(routes)):
            out = m.changes(DOER, "MOM 52")
        c = out["changes"][0]
        self.assertEqual((c["what"], c["by"], c["change"]),
                         ("Due date revised", "Process Coordinator", "01 Dec 2026 -> 08 Dec 2026"))
        self.assertEqual(out["now"]["first_due"], "01 Dec 2026")


if __name__ == "__main__":
    unittest.main()
