import unittest

import features
import features.recruitment as m
import tasks
import writes
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
HR = scope("AR000356", "HR")
OTHER = scope("AR000143")
ADMIN_TOOLS = {"recruitment_jobs", "recruitment_applications", "recruitment_prepare_status",
               "recruitment_prepare_verdict"}


class RecruitmentTest(unittest.TestCase):
    def test_access(self):
        names = {t["name"] for t in features.tools_for(HR)}
        self.assertTrue(ADMIN_TOOLS | {"recruitment_openings"} <= names)
        names = {t["name"] for t in features.tools_for(OTHER)}
        self.assertIn("recruitment_openings", names)
        self.assertFalse(names & ADMIN_TOOLS)
        # full access reads jobs / applications (owner, 24-Dec-2026); HR decisions stay with HR
        names = {t["name"] for t in features.tools_for(scope("AR002251", all_access=True))}
        self.assertTrue({"recruitment_jobs", "recruitment_applications"} <= names)
        self.assertFalse(names & {"recruitment_prepare_status", "recruitment_prepare_verdict"})
        with patch_all(FakeDB()):
            with self.assertRaises(tasks.ScopeError):
                m.run(OTHER, PHONE, "recruitment_applications", {"job": "1"}, new_state())

    def test_openings_open_only_no_salary(self):
        db = FakeDB({"FROM hrms.jobs": [{"job_code": "AR-1", "title": "Site Engineer", "status": "Open"}]})
        with patch_all(db):
            out = m.run(OTHER, PHONE, "recruitment_openings", {"q": "engineer"}, new_state())
        self.assertEqual(out["count"], 1)
        sql = db.queries[-1]
        self.assertIn("j.status = 'Open'", sql)
        self.assertNotIn("salary", sql.lower())

    def test_applications_no_contact(self):
        db = FakeDB({"job_id, job_code, title, status FROM hrms.jobs": [{"job_id": 4, "job_code": "J4",
                                                                       "title": "QS", "status": "Open"}],
                     "FROM hrms.applications a": [{"application_id": 9, "full_name": "A B",
                                                   "status": "Interviewed", "interview_id": 3}]})
        with patch_all(db):
            out = m.run(HR, PHONE, "recruitment_applications", {"job": "4"}, new_state())
        self.assertEqual(out["applications"][0]["stage"], "Interview complete")
        sql = db.queries[-1].lower()
        for col in ("a.email", "a.phone", "ctc", "current_location", "cover_letter"):
            self.assertNotIn(col, sql)

    def test_status_propose_and_apply(self):
        db = FakeDB({
            "FROM hrms.applications a JOIN hrms.jobs j": [
                {"application_id": 9, "applicant_id": 77, "job_id": 4, "status": "Submitted", "title": "QS",
                 "full_name": "A B"}],
            "FROM hrms.applicants": [{"email": "x@example.com", "phone": "910000000000", "whatsapp_opt_in": 1}],
        })
        with patch_all(db) as sent:
            with self.assertRaises(tasks.ScopeError):
                m.run(HR, PHONE, "recruitment_prepare_status", {"application_id": 9, "status": "Submitted"},
                      new_state())
            m.run(HR, PHONE, "recruitment_prepare_status",
                  {"application_id": 9, "status": "Shortlisted", "note": "Well done"}, new_state())
            p = sent["store"]["pending." + PHONE]
            self.assertEqual(p["action"], "feat:recruitment:status")
            with self.assertRaises(writes.WriteError):
                m._set_status(p["params"], "AR000143", PHONE)
            self.assertEqual(db.writes, [])
            msg = features.execute(p["action"], p["params"], "AR000356", PHONE)
        self.assertIn("Shortlisted", msg)
        sqls = [w for w, _ in db.writes]
        self.assertTrue(sqls[0].startswith("SELECT") and "FOR UPDATE" in sqls[0])
        self.assertTrue(any(s.startswith("UPDATE hrms.applications SET status=%s") for s in sqls))
        ev = [p for s, p in db.writes if "INSERT INTO hrms.application_events" in s][0]
        self.assertEqual(ev[:3], (9, "Submitted", "Shortlisted"))
        self.assertEqual(ev[4], "AR000356")
        self.assertEqual(len([s for s in sqls if "INSERT INTO hrms.notifications" in s]), 1)
        chans = [p[2] for s, p in db.writes if "notification_deliveries" in s]
        self.assertEqual(chans, ["email", "whatsapp"])
        self.assertEqual(sent["wa"], [])             # the bot itself sends nothing

    def test_verdict(self):
        db = FakeDB({"FROM hrms.interview_integrity ii": [{"interview_id": 5, "band": "review",
                                                           "hr_verdict": "not_reviewed", "full_name": "A B",
                                                           "title": "QS"}],
                     "FROM hrms.interview_integrity WHERE": [{"interview_id": 5}]})
        with patch_all(db) as sent:
            with self.assertRaises(tasks.ScopeError):
                m.run(HR, PHONE, "recruitment_prepare_verdict", {"interview_id": 5, "verdict": "bad"}, new_state())
            m.run(HR, PHONE, "recruitment_prepare_verdict",
                  {"interview_id": 5, "verdict": "cleared", "remark": "ok"}, new_state())
            p = sent["store"]["pending." + PHONE]
            self.assertEqual(features.execute(p["action"], p["params"], "AR000356", PHONE), "Verdict recorded.")
        upd = [(s, q) for s, q in db.writes if s.startswith("UPDATE hrms.interview_integrity")]
        self.assertEqual(upd[0][1], ("cleared", "ok", 5))
        db = FakeDB({})
        with patch_all(db):
            with self.assertRaises(writes.WriteError):
                m._verdict({"interview_id": 6, "verdict": "cleared"}, "AR000356", PHONE)
            with self.assertRaises(tasks.ScopeError):
                m.run(HR, PHONE, "recruitment_prepare_verdict", {"interview_id": 6, "verdict": "cleared"},
                      new_state())


if __name__ == "__main__":
    unittest.main()
