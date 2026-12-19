import time
import unittest
from unittest import mock

import features
import tasks
import writes
from features import process_change as pc
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
ROW = {"task_id": 1065, "submit_emp_id": "AR002273", "specialization": "FMS", "raised_by": "Sanjib Roy",
       "department": "Civil", "reporting_director": "Ajay Kumar Shroff", "reporting_director_emp_id": "AR000582",
       "fms_name": "Task Creation", "fms_keys": "new_task_creation_fms", "problem": "Doer change",
       "solution": "Change doer", "current_stage": None, "status": None, "decision": None,
       "created_at": "2026-12-10T18:02:28", "fms_file": "x.pdf"}


def _db(row=None, extra=None):
    routes = {
        "FROM process_change_request_form.tasks t": [dict(ROW, **(row or {}))],
        "Reporting_DOER_id, alcovedb_2024.emp_name(Reporting_DOER_id) AS director": [
            {"Department": "Civil", "Reporting_DOER_id": "AR000582", "director": "Ajay Kumar Shroff", "name": "Me"}],
        "TRIM(Reporting_DOER_id) AS director": [{"Department": "Civil", "director": "AR000582"}],
        "FROM alcovedb_2024.fms_definition": [],
        "FROM alcovedb_2024.fms_project": [{"project_name": "NEW KOLKATA - SANGAM"},
                                           {"project_name": "NEW KOLKATA - TRIVENI"}],
    }
    routes.update(extra or {})
    return FakeDB(routes)


class ProcessChangeTests(unittest.TestCase):
    def test_module_and_tools_for_everyone(self):
        self.assertIn("process_change", [m.NAME for m in features.modules()])
        with patch_all(_db()):
            names = [t["name"] for t in features.tools_for(scope("AR000143"))]
        for n in ("process_change_list", "process_changes_for", "process_change_get", "prepare_process_change_raise"):
            self.assertIn(n, names)

    def test_list_visibility_like_the_dashboard(self):
        db = _db()
        with patch_all(db):
            out = pc.run(scope("AR002273"), PHONE, "process_change_list", {"box": "all"}, new_state())
            plain = db.queries[-1]
            pc.run(scope("AR001982"), PHONE, "process_change_list", {"box": "all"}, new_state())
            admin = db.queries[-1]
        self.assertIn("t.submit_emp_id IN ('AR002273')", plain)
        self.assertIn("IN ('AR002273')", plain.split("OR COALESCE")[1])     # acting for = self only
        self.assertNotIn("submit_emp_id IN", admin)                         # sees every request
        r = out["requests"][0]
        self.assertEqual((r["id"], r["status"], r["type"]), (1065, "Pending decision", "FMS"))

    def test_to_decide_for_an_ea_includes_her_directors_codes(self):
        db = _db()
        with patch_all(db):
            pc.run(scope("AR002267"), PHONE, "process_change_list", {"box": "to_decide"}, new_state())
        sql = db.queries[-1]
        for c in ("AR000049", "AR000148", "AR000582", "AR000915"):        # every Ajay Kumar Shroff code
            self.assertIn(c, sql)
        self.assertIn("NOT IN ('Completed','Rejected')", sql)

    def test_for_fms_exact_key_match(self):
        db = _db(extra={"FROM process_change_request_form.tasks t": [
            ROW, dict(ROW, task_id=1, fms_keys="new_task_creation_fms_x")]})
        with patch_all(db):
            out = pc.run(scope("AR000143"), PHONE, "process_changes_for", {"fms": "task creation"}, new_state())
        self.assertEqual(out["fms_key"], "new_task_creation_fms")
        self.assertEqual([r["id"] for r in out["requests"]], [1065])
        self.assertNotIn("REPLACE", db.queries[-1])

    def test_get_visibility_and_pdf(self):
        hidden = {"fms_keys": "", "specialization": "Checklist"}
        with patch_all(_db(hidden)):
            with self.assertRaises(tasks.ScopeError):
                pc.run(scope("AR000143"), PHONE, "process_change_get", {"task_id": 1065}, new_state())
        st = new_state()
        with patch_all(_db()):           # tagged to an FMS: on its dashboard for everyone
            out = pc.run(scope("AR000143"), PHONE, "process_change_get", {"task_id": 1065, "send": "pdf"}, st)
        self.assertEqual(out["id"], 1065)
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))

    def test_raise_needs_the_document_then_inserts_like_the_portal(self):
        db = _db()
        s3 = mock.MagicMock()
        with patch_all(db) as sent, \
                mock.patch("whatsapp.download_media", return_value=(b"data", "application/pdf")), \
                mock.patch("attachments._client", return_value=(s3, {"bucket": "b", "prefix": ""})):
            args = {"fms_name": "Task Creation FMS", "problem": "p", "solution": "s", "project": "sangam"}
            with self.assertRaises(tasks.ScopeError):
                pc.run(scope("AR002273"), PHONE, "prepare_process_change_raise", args, new_state())
            with self.assertRaises(tasks.ScopeError):
                pc.run(scope("AR002273"), PHONE, "prepare_process_change_raise", dict(args, solution=""), new_state())
            sent["store"]["media." + PHONE] = {"msg": {}, "at": time.time(), "name": "proof sheet.pdf"}
            for bad in ("", "new kolkata", "nowhere"):        # missing, ambiguous, unknown project
                with self.assertRaises(tasks.ScopeError):
                    pc.run(scope("AR002273"), PHONE, "prepare_process_change_raise", dict(args, project=bad),
                           new_state())
            res = pc.run(scope("AR002273"), PHONE, "prepare_process_change_raise", args, new_state())
            self.assertIn("Project: NEW KOLKATA - SANGAM", res["summary"])
            self.assertIn("new_task_creation_fms", res["summary"])
            p = sent["store"]["pending." + PHONE]
            msg = features.execute(p["action"], p["params"], p["actor"], PHONE)
        self.assertIn("Process Change #1 raised", msg)
        ins = next(p for s, p in db.writes if s.startswith("INSERT INTO process_change_request_form.tasks"))
        self.assertEqual(ins[:4], ("AR002273", "Civil", "AR000582", "AR002273"))
        self.assertTrue(ins[7].endswith("_proof_sheet.pdf"))
        self.assertEqual(ins[-1], "NEW KOLKATA - SANGAM")
        self.assertTrue(s3.put_object.call_args.kwargs["Key"].startswith("static/fms_uploads/"))
        tag = next(p for s, p in db.writes if "SET fms_keys" in s)
        self.assertEqual(tag, ("new_task_creation_fms", 1))

    def test_raise_rechecks_employee_in_transaction(self):
        db = _db(extra={"TRIM(Reporting_DOER_id) AS director": []})
        with patch_all(db) as sent, \
                mock.patch("whatsapp.download_media", return_value=(b"data", "application/pdf")), \
                mock.patch("attachments._client", return_value=(mock.MagicMock(), {"bucket": "b"})):
            sent["store"]["media." + PHONE] = {"msg": {}, "at": 5.0, "name": "a.pdf"}
            with mock.patch("actions._media", return_value=sent["store"]["media." + PHONE]):
                with self.assertRaises(writes.WriteError):
                    pc._raise({"emp": "AR002273", "fms_name": "x", "problem": "p", "solution": "s", "media_at": 5.0},
                              "AR002273", PHONE)


if __name__ == "__main__":
    unittest.main()
