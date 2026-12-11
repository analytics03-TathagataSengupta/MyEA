import os
import unittest
from unittest import mock

import features
from features import walk_in as w
from tests.fake import FakeDB, new_state, patch_all, scope

POOL = [{"c": "AR000500"}, {"c": "AR000501"}]


def _db(extra=None, rowcount=1):
    routes = {
        "rotation_pool UNION": POOL,                      # _flow_people
        "role = 'superuser'": [],
        "fms_access WHERE is_view = 1 AND role IN": [],   # _view_all -> not view-all
        "FROM alcovedb_2024.fms_step": [{"step_code": "P1A", "title": "CALL THE CLIENT"}],
        "FROM fms_direct_client_walk_in_main.tasks t": [{
            "task_id": 9, "task_name": "DCWI-77", "current_stage": "P1A", "status": "Pending",
            "doer": "Exec One", "visitor": "Visitor V", "contact_number": "98xxxxxx01",
            "project_name": "NEW KOLKATA SANGAM", "reference": "Facebook", "visit_time": None}],
        "FROM sales_planned_site_visit_fms.tasks t": [{
            "task_id": 3, "task_name": "SV-X-20261211", "current_stage": "P7", "status": "Pending",
            "lead_name": "Lead L", "lead_mobile": "97xxxxxx02", "visit_date": "2026-12-11"}],
    }
    routes.update(extra or {})
    return FakeDB(routes, rowcount=rowcount)


class WalkInTests(unittest.TestCase):
    def setUp(self):
        w._PEOPLE.update(at=0.0, codes=set())

    def test_module_listed(self):
        self.assertIn("walk_in", [m.NAME for m in features.modules()])

    def test_list_tool_only_for_people_in_the_flows(self):
        db = _db()
        with patch_all(db):
            names = [t["name"] for t in features.tools_for(scope("AR000143"))]
            self.assertNotIn("walk_in_list", names)
            self.assertNotIn("walk_in_register", names)
            w._PEOPLE.update(at=0.0)
            names = [t["name"] for t in features.tools_for(scope("AR000500"))]
            self.assertIn("walk_in_list", names)
            self.assertNotIn("walk_in_register", names)   # off by default

    def test_list_shape_and_involved_rule(self):
        db = _db()
        with patch_all(db):
            out = w.run(scope("AR000500"), "91", "walk_in_list", {"when": "pending"}, new_state())
        wi = out["walk_ins"][0]
        self.assertEqual(wi["task"], "DCWI-77")
        self.assertEqual(wi["step"], "P1A CALL THE CLIENT")
        self.assertEqual(wi["contact"], "98xxxxxx01")
        self.assertNotIn("email", wi)
        self.assertEqual(out["planned_site_visits"][0]["client"], "Lead L")
        sql = " ".join(q for q in db.queries if "fms_direct_client_walk_in_main.tasks t" in q)
        self.assertIn("UPPER(TRIM(t.`actual_emp_code`)) IN ('AR000500')", sql)
        self.assertIn("emp_hod(t.`actual_emp_code`)", sql)
        self.assertIn("UPPER(t.`emp_code`) LIKE '%AR000500%'", sql)
        self.assertIn("status NOT IN", sql)
        self.assertNotIn("REPLACE", sql)

    def test_view_all_has_no_person_filter(self):
        db = _db({"fms_access WHERE is_view = 1 AND role IN": [{"ok": 1}]})
        with patch_all(db):
            w.run(scope("AR000623"), "91", "walk_in_list", {"kind": "walk_in", "when": "2026-12-10"}, new_state())
        sql = next(q for q in db.queries if "fms_direct_client_walk_in_main.tasks t" in q)
        self.assertNotIn("actual_emp_code`)) IN", sql)
        self.assertIn("DATE(vr.`timestamp`) = '2026-12-10'", sql)

    def test_bad_date_refused(self):
        with patch_all(_db()):
            with self.assertRaises(w.tasks.ScopeError):
                w.run(scope("AR000500"), "91", "walk_in_list", {"when": "next fortnight"}, new_state())

    def test_register_refused_when_off(self):
        with patch_all(_db()), mock.patch.dict(os.environ, {"WALK_IN_REGISTER": ""}):
            with self.assertRaises(w.tasks.ScopeError):
                w.run(scope("AR000500"), "91", "walk_in_register",
                      {"name": "V", "contact_number": "9800000001"}, new_state())

    def test_register_refused_for_non_superuser(self):
        with patch_all(_db()), mock.patch.dict(os.environ, {"WALK_IN_REGISTER": "1"}):
            with self.assertRaises(w.tasks.ScopeError):
                w.run(scope("AR000500"), "91", "walk_in_register",
                      {"name": "V", "contact_number": "9800000001"}, new_state())

    def test_register_requires_name_and_contact(self):
        db = _db({"role = 'superuser'": [{"ok": 1}]})
        with patch_all(db), mock.patch.dict(os.environ, {"WALK_IN_REGISTER": "1"}):
            with self.assertRaises(w.tasks.ScopeError):
                w.run(scope("AR000773"), "91", "walk_in_register",
                      {"name": "V", "contact_number": "  "}, new_state())

    def test_register_propose_then_action(self):
        db = _db({"role = 'superuser'": [{"ok": 1}],
                  "COUNT(*) AS n FROM fms_direct_client_walk_in_task": [{"n": 0}],
                  "WHERE visitor_reg_id": [{"current_stage": "P1A", "doer": "Exec One"},
                                           {"current_stage": "P1B", "doer": "Exec Two"}]})
        with patch_all(db) as sent, mock.patch.dict(os.environ, {"WALK_IN_REGISTER": "1"}):
            phone = "919999999999"
            out = w.run(scope("AR000773"), phone, "walk_in_register",
                        {"name": "Visitor V", "contact_number": "98000 00001",
                         "project_name": "NEW KOLKATA SANGAM", "tower_number": "T5",
                         "reference": "Facebook"}, new_state())
            self.assertEqual(out["status"], "awaiting_confirmation")
            pend = sent["store"]["pending." + phone]
            self.assertEqual(pend["action"], "feat:walk_in:register")
            self.assertEqual(pend["params"]["site"], "NEW KOLKATA")
            self.assertEqual(pend["params"]["handle_person_name"], "AR000773")
            self.assertEqual(sent["wa"], [])                     # nobody messaged
            msg = features.execute(pend["action"], pend["params"], "AR000773", phone)
        self.assertIn("DCWI-1", msg)
        self.assertIn("P1B with Exec Two", msg)
        sqls = [s for s, _ in db.writes]
        self.assertTrue(any("role = 'superuser'" in s for s in sqls))   # re-check in the tx
        ins = [(s, p) for s, p in db.writes if s.startswith("INSERT INTO fms_direct_client_walk_in_task.visitor_registrations")]
        self.assertEqual(len(ins), 1)
        params = ins[0][1]
        self.assertEqual(len(params), 25)
        self.assertEqual(params[1], "NEW KOLKATA")
        self.assertEqual(params[5], "Visitor V")
        self.assertEqual(params[16], 1)                         # number_of_visitors default

    def test_action_rechecks_permission(self):
        import writes
        db = _db()                                              # no superuser row
        with patch_all(db), mock.patch.dict(os.environ, {"WALK_IN_REGISTER": "1"}):
            with self.assertRaises(writes.WriteError):
                w._exec_register({"name": "V"}, "AR000500", "91")
        self.assertFalse(any(s.startswith("INSERT") for s, _ in db.writes))

    def test_action_off_when_flag_removed(self):
        import writes
        with patch_all(_db()), mock.patch.dict(os.environ, {"WALK_IN_REGISTER": ""}):
            with self.assertRaises(writes.WriteError):
                w._exec_register({"name": "V"}, "AR000773", "91")

    def test_future_visit_time_refused(self):
        db = _db({"role = 'superuser'": [{"ok": 1}]})
        with patch_all(db), mock.patch.dict(os.environ, {"WALK_IN_REGISTER": "1"}):
            with self.assertRaises(w.tasks.ScopeError):
                w.run(scope("AR000773"), "91", "walk_in_register",
                      {"name": "V", "contact_number": "9800000001", "visit_time": "2099-01-01 10:00"},
                      new_state())


if __name__ == "__main__":
    unittest.main()
