import hashlib
import io
import os
import time
import unittest
from datetime import datetime
from unittest import mock

import features
import tasks
import writes
from features import sign_desk as sd
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
REQ = {"id": "AS-20261209-E6LV", "subject": "Checklist change", "remarks": "", "due_date": None,
       "sender_code": "AR000143", "director_code": "AR000979", "status": "ea", "placement": "last",
       "file_name": "doc.pdf", "page_count": 3, "file_id": "a" * 32, "work_id": "b" * 32, "final_id": None,
       "ea_code": None, "ea_remarks": None, "ea_at": None, "director_remarks": None, "director_at": None,
       "prev_id": None, "created_at": "2026-12-09T16:55:10", "updated_at": "2026-12-09T16:55:10"}
NAMES = [{"Emp_Code": "AR000143", "name": "Sender S"}, {"Emp_Code": "AR000979", "name": "Yashaswi Shroff"},
         {"Emp_Code": "AR002183", "name": "Pamela Nath Dutta"}]


def _db(req=None, extra=None):
    req = dict(REQ, **(req or {}))
    routes = {
        "GET_LOCK": [{"l": 1}],
        "SELECT hash FROM alcovedb_2024.sign_desk_audit": [{"hash": "f" * 64}],
        "FROM alcovedb_2024.sign_desk_audit WHERE req_id": [],
        "SELECT 1 FROM alcovedb_2024.sign_desk_request": [],
        "FROM alcovedb_2024.sign_desk_ext": [],
        "FROM alcovedb_2024.sign_desk_request": [req],
        "Mobile_Official": [{"Emp_Code": "AR000979", "Mobile_Official": "98300 00000", "Whatsapp": "",
                             "Contact_number": "", "STATUS": "ACTIVE"}],
        "SELECT DISTINCT UPPER(TRIM(Reporting_DOER_id))": [{"c": "AR000979"}, {"c": "AR000046"}],
        "Person_Accountable AS name, Designation, STATUS": [
            {"Emp_Code": "AR000979", "name": "Yashaswi Shroff", "Designation": "ED", "STATUS": "ACTIVE"},
            {"Emp_Code": "AR000046", "name": "Amar Nath Shroff", "Designation": "CMD", "STATUS": "ACTIVE"}],
        "SELECT Reporting_DOER_id FROM": [{"Reporting_DOER_id": "AR000166"}],
        "FROM alcovedb_2024.sign_desk_profile": [{"consent_at": "2026-11-01", "consent_version": sd.NOTICE_VERSION}],
        "Person_Accountable AS name FROM alcovedb_2024.Employee_Master": NAMES,
    }
    routes.update(extra or {})
    return FakeDB(routes)


def _confirm(sent):
    p = sent["store"]["pending." + PHONE]
    return features.execute(p["action"], p["params"], p["actor"], PHONE)


class SignDeskTests(unittest.TestCase):
    def setUp(self):
        sd._DIRS.update(at=0.0, list=[])

    def test_module_listed(self):
        self.assertIn("sign_desk", [m.NAME for m in features.modules()])

    def test_review_tool_only_for_eas(self):
        with patch_all(_db()):
            plain = [t["name"] for t in features.tools_for(scope("AR000143"))]
            ea = [t["name"] for t in features.tools_for(scope("AR002183"))]
        self.assertIn("signdesk_list", plain)
        self.assertIn("prepare_signdesk_submit", plain)
        self.assertNotIn("prepare_signdesk_review", plain)
        self.assertIn("prepare_signdesk_review", ea)

    def test_list_shape_for_ea(self):
        db = _db()
        with patch_all(db):
            out = sd.run(scope("AR002183"), PHONE, "signdesk_list", {"box": "to_review"}, new_state())
        item = out["to_review_as_ea"][0]
        self.assertEqual(item["ref"], REQ["id"])
        self.assertEqual(item["status"], "waiting for EA review")
        self.assertEqual(item["signer"], "Yashaswi Shroff")
        self.assertIn("/sign_desk#req=AS-20261209-E6LV", item["link"])
        sql = next(q for q in db.queries if "status = 'ea'" in q)
        self.assertIn("'AR000979'", sql)          # every code of the director she handles
        self.assertIn("'AR000166'", sql)

    def test_all_open_only_for_admins(self):
        with patch_all(_db()):
            with self.assertRaises(tasks.ScopeError):
                sd.run(scope("AR000143"), PHONE, "signdesk_list", {"box": "all_open"}, new_state())
            out = sd.run(scope("AR000623"), PHONE, "signdesk_list", {"box": "all_open"}, new_state())
        self.assertEqual(len(out["all_open"]), 1)

    def test_get_refused_for_a_stranger(self):
        with patch_all(_db()):
            with self.assertRaises(tasks.ScopeError):
                sd.run(scope("AR000500"), PHONE, "signdesk_get", {"ref": REQ["id"]}, new_state())
            with self.assertRaises(tasks.ScopeError):
                sd.run(scope("AR000143"), PHONE, "signdesk_get", {"ref": "x'; DROP"}, new_state())

    def test_get_sends_the_pdf(self):
        st = new_state()
        with patch_all(_db({"status": "approved", "final_id": "c" * 32})), \
                mock.patch("attachments.fetch", return_value=(b"%PDF-1.4", "x.pdf", "application/pdf")) as f:
            out = sd.run(scope("AR000143"), PHONE, "signdesk_get", {"ref": REQ["id"], "send": "auto"}, st)
        f.assert_called_with("intrasite", "sign_desk/" + "c" * 32 + ".pdf")
        self.assertTrue(st["files"][0][1].startswith("SIGNED_"))
        self.assertEqual(out["status"], "signed")

    def test_forward_by_ea_writes_like_the_portal(self):
        db = _db()
        with patch_all(db) as sent, \
                mock.patch("attachments.fetch", return_value=(b"%PDF-1.4", "x.pdf", "application/pdf")):
            res = sd.run(scope("AR002183"), PHONE, "prepare_signdesk_review",
                         {"ref": REQ["id"], "action": "forward", "remarks": "ok"}, new_state())
            self.assertEqual(res["status"], "awaiting_confirmation")
            self.assertEqual(db.writes, [])                       # nothing before YES
            msg = _confirm(sent)
        sqls = [s for s, _ in db.writes]
        self.assertIn("Sent for signature", msg)
        self.assertTrue(any("FOR UPDATE" in s and "sign_desk_request" in s for s in sqls))
        upd = next((s, p) for s, p in db.writes if s.startswith("UPDATE alcovedb_2024.sign_desk_request"))
        self.assertIn("status='director'", upd[0])
        self.assertEqual(upd[1][:2], ("AR002183", "ok"))
        audits = [p for s, p in db.writes if s.startswith("INSERT INTO alcovedb_2024.sign_desk_audit")]
        self.assertEqual([a[2] for a in audits], ["forwarded", "wa_sent"])
        self.assertEqual(audits[0][4], "sent for signature · ok")
        self.assertEqual(audits[0][7], "f" * 64)                   # chained to the last hash
        self.assertTrue(any(s.startswith("INSERT INTO alcovedb_2024.sign_desk_wa_link") for s in sqls))
        self.assertEqual(sent["docs"][0][0], "919830000000")       # official mobile, like _phone_of
        self.assertTrue(sent["wa"])                                # the sender is told

    def test_audit_hash_is_the_portals(self):
        db = _db()
        with patch_all(db):
            with writes.tx() as cur:
                h = sd._audit(cur, "AR002183", "forwarded", REQ["id"], "note")
        p = db.writes[-1][1]
        e = {"at": p[0], "actor": "AR002183", "action": "forwarded", "req": REQ["id"], "note": "note", "ip": ""}
        self.assertEqual(h, hashlib.sha256(("f" * 64 + sd._canon(e)).encode()).hexdigest())

    def test_forward_rechecked_inside_the_transaction(self):
        with patch_all(_db({"status": "director"})):
            with self.assertRaises(writes.WriteError):
                sd._decide({"ref": REQ["id"], "action": "forward", "remarks": ""}, "AR002183", PHONE)
            with self.assertRaises(writes.WriteError):           # not her director's file
                sd._decide({"ref": REQ["id"], "action": "forward", "remarks": ""}, "AR001738", PHONE)

    def test_review_refusals(self):
        with patch_all(_db()):
            with self.assertRaises(tasks.ScopeError):            # not the EA of this signer
                sd.run(scope("AR001738"), PHONE, "prepare_signdesk_review",
                       {"ref": REQ["id"], "action": "forward"}, new_state())
            with self.assertRaises(tasks.ScopeError):            # return needs remarks
                sd.run(scope("AR002183"), PHONE, "prepare_signdesk_review",
                       {"ref": REQ["id"], "action": "return"}, new_state())

    def test_reject_by_signer_only_with_remarks(self):
        db = _db({"status": "director"})
        with patch_all(db) as sent:
            with self.assertRaises(tasks.ScopeError):
                sd.run(scope("AR000143"), PHONE, "prepare_signdesk_reject", {"ref": REQ["id"], "remarks": "x"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                sd.run(scope("AR000979"), PHONE, "prepare_signdesk_reject", {"ref": REQ["id"], "remarks": " "}, new_state())
            sd.run(scope("AR000979"), PHONE, "prepare_signdesk_reject", {"ref": REQ["id"], "remarks": "wrong data"}, new_state())
            msg = _confirm(sent)
        self.assertIn("Rejected", msg)
        upd = next(p for s, p in db.writes if s.startswith("UPDATE alcovedb_2024.sign_desk_request"))
        self.assertEqual(upd[0], "wrong data")
        self.assertIn("status='rejected'", next(s for s, _ in db.writes if s.startswith("UPDATE")))

    def test_reject_of_workflow_document_goes_to_portal(self):
        db = _db({"status": "director"}, extra={"FROM alcovedb_2024.sign_desk_ext": [{"kind": "fms_purchase", "ref": "1:P5"}]})
        with patch_all(db):
            with self.assertRaises(tasks.ScopeError):
                sd.run(scope("AR000979"), PHONE, "prepare_signdesk_reject", {"ref": REQ["id"], "remarks": "no"}, new_state())

    def test_withdraw_by_sender_only(self):
        db = _db()
        with patch_all(db) as sent:
            with self.assertRaises(tasks.ScopeError):
                sd.run(scope("AR002183"), PHONE, "prepare_signdesk_withdraw", {"ref": REQ["id"]}, new_state())
            sd.run(scope("AR000143"), PHONE, "prepare_signdesk_withdraw", {"ref": REQ["id"]}, new_state())
            self.assertIn("Withdrawn", _confirm(sent))
        self.assertTrue(any("status='withdrawn'" in s for s, _ in db.writes))

    def test_sign_link_only_for_the_signer(self):
        db = _db({"status": "director"})
        with patch_all(db) as sent:
            with self.assertRaises(tasks.ScopeError):
                sd.run(scope("AR000143"), PHONE, "prepare_signdesk_sign_link", {"ref": REQ["id"]}, new_state())
            sd.run(scope("AR000979"), PHONE, "prepare_signdesk_sign_link", {"ref": REQ["id"]}, new_state())
            msg = _confirm(sent)
        self.assertIn("/sign_desk/wa/", msg)
        link = next(p for s, p in db.writes if s.startswith("INSERT INTO alcovedb_2024.sign_desk_wa_link"))
        self.assertEqual(link[2], "AR000979")
        self.assertNotIn(msg.split("/sign_desk/wa/")[1].split()[0], str(link))   # only the hash is stored
        self.assertIn("wa_link_new", [p[2] for s, p in db.writes if "sign_desk_audit" in s and s.startswith("INSERT")])

    def test_submit_refusals(self):
        with patch_all(_db(extra={"FROM alcovedb_2024.sign_desk_profile": []})):
            with self.assertRaises(tasks.ScopeError):            # no consent yet
                sd.run(scope("AR000143"), PHONE, "prepare_signdesk_submit", {"subject": "x"}, new_state())
        with patch_all(_db()):
            with self.assertRaises(tasks.ScopeError):            # no file sent
                sd.run(scope("AR000143"), PHONE, "prepare_signdesk_submit", {"subject": "x"}, new_state())

    def test_submit_pdf_inserts_like_api_create(self):
        db = _db()
        s3 = mock.MagicMock()
        pdf = b"%PDF-1.4\n1 0 obj << /Type /Pages >>\n2 0 obj << /Type /Page >>\n3 0 obj << /Type /Page >>"
        with patch_all(db) as sent, \
                mock.patch("whatsapp.download_media", return_value=(pdf, "application/pdf")), \
                mock.patch("attachments._client", return_value=(s3, {"bucket": "bkt", "prefix": "p"})):
            sent["store"]["media." + PHONE] = {"msg": {"type": "document"}, "at": time.time(), "name": "Bill.pdf"}
            res = sd.run(scope("AR000143"), PHONE, "prepare_signdesk_submit", {"subject": "Bill approval"}, new_state())
            self.assertIn("Yashaswi Shroff", res["summary"])     # own Reporting Doer (AR000166 -> his group)
            self.assertIn("Pamela", res["summary"])
            msg = _confirm(sent)
        self.assertIn("Sent to Sign Desk: AS-", msg)
        key = s3.put_object.call_args.kwargs["Key"]
        self.assertRegex(key, r"^p/sign_desk/[0-9a-f]{32}\.pdf$")
        ins = next(p for s, p in db.writes if s.startswith("INSERT INTO alcovedb_2024.sign_desk_request"))
        self.assertEqual(ins[4:8], ("AR000143", "AR000979", "ea", "last"))
        self.assertEqual(ins[9:11], ("Bill.pdf", 2))
        self.assertTrue(any(s.startswith("INSERT INTO alcovedb_2024.sign_desk_file") for s, _ in db.writes))
        acts = [p[2] for s, p in db.writes if s.startswith("INSERT INTO alcovedb_2024.sign_desk_audit")]
        self.assertEqual(acts, ["created", "wa_pamela_sent"])

    def test_mark_placement_left_to_portal(self):
        with patch_all(_db()) as sent:
            sent["store"]["media." + PHONE] = {"msg": {"type": "document"}, "at": time.time(), "name": "a.pdf"}
            with self.assertRaises(tasks.ScopeError):
                sd.run(scope("AR000143"), PHONE, "prepare_signdesk_submit", {"subject": "x", "placement": "mark"},
                       new_state())

    def test_photo_becomes_a_pdf(self):
        from PIL import Image
        b = io.BytesIO()
        Image.new("RGB", (400, 300), "white").save(b, "JPEG")
        out = sd._photo_pdf(b.getvalue())
        self.assertTrue(out.startswith(b"%PDF"))

    def test_reminder_off_by_default(self):
        ten = datetime(2026, 12, 14, 10, 0)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SIGNDESK_REMINDER", None)
            self.assertFalse(sd._reminder_when(ten))
        with mock.patch.dict(os.environ, {"SIGNDESK_REMINDER": "1"}):
            self.assertTrue(sd._reminder_when(ten))
            self.assertFalse(sd._reminder_when(datetime(2026, 12, 13, 10, 0)))   # Sunday


if __name__ == "__main__":
    unittest.main()
