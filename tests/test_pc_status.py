import os
import unittest
from datetime import datetime
from unittest import mock

import features
import tasks
from features import pc_status as ps
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
NOW = datetime(2026, 12, 19, 10, 0)
BASE = {"task_id": 1065, "submit_emp_id": "AR002273", "submitted_by": "AR002273", "specialization": "FMS",
        "fms_name": "Task Creation", "fms_keys": "new_task_creation_fms", "raised_by": "Sanjib Roy",
        "reporting_director_emp_id": "AR000582", "status": None, "decision": None, "decision_remark": None,
        "decided_by": None, "decision_date": None, "approved_date": None, "approved_attachment": None,
        "decision_attachment": None, "attachment_path": None, "created_at": "2026-12-10T18:02:28"}


def _db(row=None, deleg=None, signed=None, versions=None):
    r = dict(BASE, **(row or {}))
    return FakeDB({
        "FROM process_change_request_form.tasks p": [r],
        "FROM process_change_request_form.tasks t": [r],
        "FROM alcovedb_2024.delegation_tasks": deleg or [],
        "fms_signed_copy": signed or [],
        "fms_version": versions or [],
    })


ACCEPTED = {"decision": "Accepted", "status": "Completed", "decided_by": "Ajay Kumar Shroff",
            "decision_remark": "Go ahead", "decision_date": "2026-12-12", "approved_date": "2026-12-12",
            "approved_attachment": "dec.pdf", "decision_attachment": "dec.pdf"}
DELEG = {"task_id": "DEL-20261212-0042", "task_name": "[PC-1065] Implement FMS Process Change #1065",
         "status": "Pending", "emp": "AR002251", "doer": "Tathagata Sengupta",
         "first_complete_date": "2026-12-18 18:30:00", "created_at": "2026-12-12 11:00:00"}


class PcStatusTests(unittest.TestCase):
    def test_tool_registered_for_everyone(self):
        self.assertIn("pc_status", [m.NAME for m in features.modules()])
        with patch_all(_db()):
            self.assertIn("process_change_track", [t["name"] for t in features.tools_for(scope("AR000143"))])
        self.assertIn("pc_status_wa", [j.name for j in features.jobs()])

    def test_stages_in_order(self):
        r = dict(BASE, **ACCEPTED)
        keys = [k for k, _, _ in ps.stages(r, [dict(DELEG, status="Complete")], [{"label": "Main", "uploaded_at": "2026-12-17"}],
                                           [{"version": 5, "title": "Task Creation", "published_at": "2026-12-16"}])]
        self.assertEqual(keys, ["approved", "in_progress", "fms_updated", "signed", "completed"])
        self.assertEqual([k for k, _, _ in ps.stages(dict(BASE))], [])
        rej = ps.stages(dict(BASE, decision="Rejected", status="Rejected", decision_remark="Not needed"),
                        [DELEG])
        self.assertEqual([k for k, _, _ in rej], ["rejected"])
        self.assertIn("Not needed", rej[0][2])
        # admin "Complete": approved; its own file is not a signed copy
        adm = ps.stages(dict(BASE, status="Completed", approved_attachment="x.pdf", attachment_path="x.pdf"))
        self.assertEqual([k for k, _, _ in adm], ["approved"])
        # a later admin upload of the approved attachment counts as signed
        up = ps.stages(dict(BASE, **dict(ACCEPTED, approved_attachment="signed.pdf")))
        self.assertIn("signed", [k for k, _, _ in up])

    def test_track_uses_process_change_visibility(self):
        hidden = {"fms_keys": "", "specialization": "Checklist"}
        with patch_all(_db(hidden)):
            with self.assertRaises(tasks.ScopeError):
                ps.run(scope("AR000143"), PHONE, "process_change_track", {"task_id": 1065}, new_state())
        with patch_all(_db(ACCEPTED, deleg=[DELEG])):
            out = ps.run(scope("AR002273"), PHONE, "process_change_track", {"task_id": 1065}, new_state())
        self.assertEqual(out["id"], 1065)
        self.assertEqual(out["now"], "Being changed now.")
        whats = " | ".join(t["what"] for t in out["timeline"])
        self.assertIn("Raised by Sanjib Roy", whats)
        self.assertIn("Approved by Ajay Kumar Shroff", whats)
        self.assertIn("Tathagata Sengupta", whats)

    def test_job_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PC_STATUS_WA", None)
            db = _db(ACCEPTED)
            with patch_all(db) as sent:
                self.assertEqual(ps.watch_run(NOW), 0)
            self.assertEqual(db.queries, [])
            self.assertEqual(sent["wa"], [])

    def test_job_seeds_then_tells_each_stage_once(self):
        with mock.patch.dict(os.environ, {"PC_STATUS_WA": "1"}):
            with patch_all(_db(ACCEPTED)) as sent:
                self.assertEqual(ps.watch_run(NOW), 0)                 # first run: seed only
                self.assertEqual(sent["wa"], [])
                self.assertEqual(sent["store"][ps.STATE_KEY]["told"]["1065"], ["approved"])
                store = sent["store"]
            with patch_all(_db(ACCEPTED, deleg=[DELEG])) as sent:
                sent["store"].update(store)
                self.assertEqual(ps.watch_run(NOW), 1)
                self.assertEqual(len(sent["wa"]), 1)
                to, text = sent["wa"][0]
                self.assertEqual(to, "919000000000")
                self.assertIn("Process Change #1065", text)
                self.assertIn("Being changed in the FMS", text)
                self.assertNotIn("Approved", text)
                self.assertEqual(ps.watch_run(NOW), 0)                 # told once
                self.assertEqual(len(sent["wa"]), 1)
                store = sent["store"]
            with patch_all(_db(ACCEPTED, deleg=[dict(DELEG, status="Complete")],
                               signed=[{"pc_task_id": 1065, "label": "Task Creation", "uploaded_at": "2026-12-18"}])) as sent:
                sent["store"].update(store)
                self.assertEqual(ps.watch_run(NOW), 1)
                text = sent["wa"][0][1]
                self.assertIn("Signed flowchart", text)
                self.assertIn("Completed", text)

    def test_new_request_after_seed_is_told(self):
        with mock.patch.dict(os.environ, {"PC_STATUS_WA": "1"}):
            seeded = {ps.STATE_KEY: {"seeded_at": "2026-12-15 09:00:00", "told": {}}}
            # created before the seed: history, not told
            with patch_all(_db(ACCEPTED)) as sent:
                sent["store"].update(seeded)
                self.assertEqual(ps.watch_run(NOW), 0)
                self.assertEqual(sent["store"][ps.STATE_KEY]["told"]["1065"], ["approved"])
            # created after the seed and already decided: told
            with patch_all(_db(dict(ACCEPTED, created_at="2026-12-16 10:00:00"))) as sent:
                sent["store"].update({ps.STATE_KEY: {"seeded_at": "2026-12-15 09:00:00", "told": {}}})
                self.assertEqual(ps.watch_run(NOW), 1)
                self.assertIn("Approved by Ajay Kumar Shroff", sent["wa"][0][1])
                self.assertIn("Go ahead", sent["wa"][0][1])

    def test_rejected_message(self):
        with mock.patch.dict(os.environ, {"PC_STATUS_WA": "1"}):
            with patch_all(_db({"decision": "Rejected", "status": "Rejected", "decided_by": "Ajay Kumar Shroff",
                                "decision_remark": "Use the old flow", "decision_date": "2026-12-14"})) as sent:
                sent["store"][ps.STATE_KEY] = {"seeded_at": "2026-12-01 00:00:00", "told": {"1065": []}}
                self.assertEqual(ps.watch_run(NOW), 1)
                self.assertIn("Rejected by Ajay Kumar Shroff", sent["wa"][0][1])
                self.assertIn("Use the old flow", sent["wa"][0][1])

    def test_only_reads(self):
        db = _db(ACCEPTED, deleg=[DELEG])
        with mock.patch.dict(os.environ, {"PC_STATUS_WA": "1"}):
            with patch_all(db):
                ps.watch_run(NOW)
        self.assertEqual(db.writes, [])
        self.assertTrue(all(q.lstrip().upper().startswith("SELECT") for q in db.queries))
        self.assertTrue(any("created_at >= '2026-12-01" in q for q in db.queries))


if __name__ == "__main__":
    unittest.main()
