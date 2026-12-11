import contextlib
import unittest
from unittest import mock

import actions
import features
import features.doc_handover as m
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
HM = scope("AR001177", "House Manager")
OTHER = scope("AR000143")
TASK = {"task_id": 700, "task_name": "Doc Handover: Original", "current_stage": "P2", "status": "Pending",
        "raw": {"task_details": "Sale deed T5"}}


class FakeEngine:
    REG = "alcovedb_2024"

    def __init__(self, submitters):
        self.subs = set(submitters)

    def fms_done_statuses(self, defn):
        return m.DONE

    def fms_submitters(self, defn, task):
        return self.subs


def engine(e):
    @contextlib.contextmanager
    def ctx(code=""):
        yield e
    return ctx


class DocHandoverTest(unittest.TestCase):
    def test_tools_for_everyone(self):
        names = {t["name"] for t in features.tools_for(OTHER)}
        self.assertTrue({"doc_handover_list", "doc_handover_status", "doc_handover_prepare_accept",
                         "doc_handover_prepare_return", "doc_handover_prepare_submit"} <= names)

    def test_list_to_accept(self):
        db = FakeDB({"FROM dochandover.tasks": [{"task_id": 700, "task_name": "Doc Handover: Original",
                                                  "stage": "P2", "status": "Pending", "doer": "HM"}]})
        with patch_all(db):
            out = m.run(HM, PHONE, "doc_handover_list", {"box": "to_accept"}, new_state())
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["handovers"][0]["where"], m.STEP_TITLE["P2"])
        sql = db.queries[-1]
        self.assertIn("TRIM(t.current_stage) = 'P2'", sql)
        self.assertIn("'AR001177'", sql)
        self.assertIn("t.is_view = 1", sql)
        self.assertNotIn("REPLACE(", sql)          # the MCP read path refuses REPLACE

    def test_everything_needs_view_all(self):
        db = FakeDB({"fms_access": []})
        with patch_all(db):
            with self.assertRaises(tasks.ScopeError):
                m.run(OTHER, PHONE, "doc_handover_list", {"box": "everything"}, new_state())
        db = FakeDB({"fms_access": [{"ok": 1}], "FROM dochandover.tasks": []})
        with patch_all(db):
            self.assertEqual(m.run(OTHER, PHONE, "doc_handover_list", {"box": "everything"}, new_state())["count"], 0)

    def test_status_permission(self):
        row = {"task_id": 700, "task_name": "Doc Handover: Original", "stage": "P2", "status": "Pending",
               "actual_emp_code": "AR001177", "pool": "AR001177", "created_emp_code": "AR000500", "is_view": 1}
        db = FakeDB({"FROM dochandover.tasks": [row], "fms_access": [], "fms_task_value": [
            {"field_key": "doc_type", "value": "Original"}], "task_updates": []})
        with patch_all(db):
            with self.assertRaises(tasks.ScopeError):
                m.run(OTHER, PHONE, "doc_handover_status", {"task_id": 700}, new_state())
            out = m.run(scope("AR000500"), PHONE, "doc_handover_status", {"task_id": 700}, new_state())
        self.assertEqual(out["doc_type"], "Original")
        self.assertNotIn("pool", out)

    def test_engine_step_permission(self):
        defn = {"fms_key": m.FMS_KEY, "title": "FMS - DOCUMENTS HANDED OVER"}
        import writes
        with mock.patch.object(writes, "engine_ctx", engine(FakeEngine({"AR001177"}))), \
                mock.patch.object(actions, "_load_task", lambda e, db, tid: (defn, dict(TASK))):
            title, task, override = m._engine_step(HM, 700)
            self.assertFalse(override)
            with self.assertRaises(tasks.ScopeError):
                m._engine_step(OTHER, 700)
            _, _, override = m._engine_step(scope("AR002251", all_access=True), 700)
            self.assertTrue(override)                 # owner's rule: full access may submit any step
        closed = dict(TASK, status="Completed")
        with mock.patch.object(writes, "engine_ctx", engine(FakeEngine({"AR001177"}))), \
                mock.patch.object(actions, "_load_task", lambda e, db, tid: (defn, closed)):
            with self.assertRaises(tasks.ScopeError):
                m._engine_step(HM, 700)

    def test_accept_and_return_propose(self):
        with patch_all(FakeDB()) as sent, \
                mock.patch.object(m, "_engine_step", lambda s, t: ("DH", dict(TASK), False)):
            with self.assertRaises(tasks.ScopeError):     # return needs a reason
                m.run(HM, PHONE, "doc_handover_prepare_return", {"task_id": 700}, new_state())
            out = m.run(HM, PHONE, "doc_handover_prepare_accept", {"task_id": 700}, new_state())
            self.assertEqual(out["status"], "awaiting_confirmation")
            p = sent["store"]["pending." + PHONE]
            self.assertEqual(p["action"], "feat:doc_handover:decide")
            self.assertEqual((p["params"]["stage"], p["params"]["decision"]), ("P2", "Yes"))
            m.run(HM, PHONE, "doc_handover_prepare_return", {"task_id": 700, "remark": "Unsigned"}, new_state())
            p = sent["store"]["pending." + PHONE]
            self.assertEqual((p["params"]["decision"], p["params"]["remark"]), ("No", "Unsigned"))
            with self.assertRaises(tasks.ScopeError):     # at P2, not P1
                m.run(HM, PHONE, "doc_handover_prepare_resubmit", {"task_id": 700}, new_state())
            called = []
            with mock.patch.object(actions, "_exec_fms_submit", lambda pp, a, ph: called.append(pp) or "ok"):
                self.assertEqual(features.execute(p["action"], p["params"], "AR001177", PHONE), "ok")
            self.assertEqual(called[0]["task_db"], "dochandover")
            self.assertEqual(called[0]["expected_stage"] if "expected_stage" in called[0] else called[0]["stage"], "P2")
            self.assertIn("Not saved", m._decide({**p["params"], "task_db": "other"}, "AR001177", PHONE))

    def test_submit(self):
        with patch_all(FakeDB()) as sent, \
                mock.patch.object(actions, "_media", lambda ph: None):
            with self.assertRaises(tasks.ScopeError):     # scanned copy required
                m.run(OTHER, PHONE, "doc_handover_prepare_submit",
                      {"doc_type": "Original", "details": "Sale deed"}, new_state())
        with patch_all(FakeDB()) as sent, \
                mock.patch.object(actions, "_media", lambda ph: {"name": "scan.pdf"}), \
                mock.patch.object(m, "_engine_raise_check", lambda s, v, p: "FMS - DOCUMENTS HANDED OVER"):
            with self.assertRaises(tasks.ScopeError):
                m.run(OTHER, PHONE, "doc_handover_prepare_submit", {"doc_type": "Fax", "details": "x"}, new_state())
            out = m.run(OTHER, PHONE, "doc_handover_prepare_submit",
                        {"doc_type": "original", "details": "Sale deed", "receiver": "AR001177"}, new_state())
            self.assertIn("scan.pdf", out["summary"])
            p = sent["store"]["pending." + PHONE]
            self.assertEqual(p["action"], "feat:doc_handover:raise")
            self.assertEqual(p["params"]["values"], {"doc_type": "Original", "details": "Sale deed",
                                                     "receiver": "AR001177"})
            self.assertEqual(p["params"]["task_name"], "Doc Handover: Original")
            self.assertTrue(p["params"]["attach"])
            with mock.patch.object(actions, "_exec_fms_raise", lambda pp, a, ph: "raised"):
                self.assertEqual(features.execute(p["action"], p["params"], "AR000143", PHONE), "raised")


if __name__ == "__main__":
    unittest.main()
