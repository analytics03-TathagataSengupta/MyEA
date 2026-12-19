import os
import unittest
from datetime import datetime
from unittest import mock

from features import sign_desk as sd
from tests.fake import FakeDB, patch_all

TEN = datetime(2026, 12, 14, 10, 0)          # Monday
BASE = {"remarks": "", "due_date": None, "placement": "last", "file_name": "doc.pdf", "page_count": 3,
        "file_id": "a" * 32, "work_id": "b" * 32, "final_id": None, "ea_code": None, "ea_remarks": None,
        "ea_at": None, "director_remarks": None, "director_at": None, "prev_id": None,
        "created_at": "2026-12-09T16:55:10", "updated_at": "2026-12-09T16:55:10"}
TO_SIGN = dict(BASE, id="AS-20261209-AAAA", subject="Bill approval", sender_code="AR000143",
               director_code="AR000979", status="director", ea_code="AR002183", ea_remarks="checked",
               due_date="2026-12-16")
TO_REVIEW = dict(BASE, id="AS-20261209-BBBB", subject="Lease draft", sender_code="AR000143",
                 director_code="AR000147", status="ea")
NAMES = [{"Emp_Code": c, "name": n} for c, n in (("AR000143", "Sender S"), ("AR000979", "Yashaswi Shroff"),
                                                 ("AR002183", "Pamela Nath Dutta"), ("AR000147", "Archana Shroff"),
                                                 ("AR001738", "Amrita Mohanty"))]
PHONES = {"AR000979": "919830000001", "AR002183": "919830000002", "AR001738": "919830000003"}


def env(**kw):
    base = {"SIGNDESK_REMINDER": "", "SIGNDESK_MORNING_LINKS": ""}
    base.update(kw)
    return mock.patch.dict(os.environ, base)


def run(rows, phones=PHONES):
    db = FakeDB({"FROM alcovedb_2024.sign_desk_request": rows,
                 "Person_Accountable AS name FROM alcovedb_2024.Employee_Master": NAMES})
    calls = []
    with patch_all(db), \
            mock.patch("whatsapp.send_text", lambda to, text, key="", **k: calls.append((to, text, key, k))), \
            mock.patch.object(sd, "_phone_of", lambda cur, code: phones.get(code, "")):
        out = sd._reminder_run(TEN)
    return db, calls, out


class MorningLinksTest(unittest.TestCase):
    def test_flags(self):
        with env():
            self.assertFalse(sd._reminder_when(TEN))
            self.assertFalse(sd._links_on())
        with env(SIGNDESK_MORNING_LINKS="1"):
            self.assertTrue(sd._reminder_when(TEN))
            self.assertFalse(sd._reminder_when(datetime(2026, 12, 13, 10, 0)))        # Sunday

    def test_signer_and_ea_get_their_own_links(self):
        with env(SIGNDESK_MORNING_LINKS="1"):
            db, calls, out = run([TO_SIGN, TO_REVIEW])
        by = {to: (text, key, k) for to, text, key, k in calls}
        self.assertEqual(set(by), set(PHONES.values()))
        for _, key, k in by.values():
            self.assertEqual(k.get("priority"), "normal")
        self.assertTrue(by["919830000001"][1].startswith("sd-morning-20261214-"))
        signer = by["919830000001"][0]
        self.assertIn("waiting for your signature", signer)
        self.assertIn("Bill approval", signer)
        self.assertIn("needed by 16 Dec 2026", signer)
        self.assertNotIn("Lease draft", signer)
        pamela = by["919830000002"][0]
        self.assertIn("copy for you", pamela)
        self.assertIn("sign as Yashaswi Shroff", pamela)
        amrita = by["919830000003"][0]
        self.assertIn("Waiting for your review (1)", amrita)
        self.assertIn("Lease draft", amrita)
        self.assertNotIn("/sign_desk/wa/", amrita)                    # no signing link to a non-EA of that signer
        ins = [p for s, p in db.writes if s.startswith("INSERT INTO alcovedb_2024.sign_desk_wa_link")]
        self.assertEqual(len(ins), 2)
        self.assertEqual([(p[1], p[2], p[3]) for p in ins],
                         [("AS-20261209-AAAA", "AR000979", "919830000001"),
                          ("AS-20261209-AAAA", "AR000979", "919830000002")])
        self.assertEqual(ins[1][6], "EA copy to AR002183 (morning list)")
        self.assertEqual((ins[0][5] - ins[0][4]).total_seconds(), 72 * 3600)
        tok_signer = signer.split("/sign_desk/wa/")[1].split()[0]
        tok_ea = pamela.split("/sign_desk/wa/")[1].split()[0]
        self.assertNotEqual(tok_signer, tok_ea)
        self.assertNotIn(tok_signer, str(ins))                       # only hashes are stored
        self.assertNotIn(tok_ea, str(ins))
        self.assertEqual(sum(1 for s, _ in db.writes if s.startswith("UPDATE alcovedb_2024.sign_desk_wa_link")), 2)
        self.assertEqual(sorted(o for _, o in out), ["sent", "sent", "sent"])

    def test_ea_with_signers_number_gets_no_second_copy(self):
        with env(SIGNDESK_MORNING_LINKS="1"):
            db, calls, _ = run([TO_SIGN], dict(PHONES, AR002183="919830000001"))
        ins = [p for s, p in db.writes if s.startswith("INSERT INTO alcovedb_2024.sign_desk_wa_link")]
        self.assertEqual(len(ins), 1)
        self.assertEqual(len(calls), 1)

    def test_unmapped_reviewer_never_gets_a_link(self):
        r = dict(TO_SIGN, ea_code="AR000555")                         # not an EA mapped to this signer
        with env(SIGNDESK_MORNING_LINKS="1"):
            db, calls, _ = run([r], dict(PHONES, AR000555="919830000009"))
        self.assertNotIn("919830000009", [c[0] for c in calls])
        self.assertIn("919830000002", [c[0] for c in calls])          # the mapped EA instead

    def test_plain_reminder_unchanged_without_links_flag(self):
        with env(SIGNDESK_REMINDER="1"):
            db, calls, _ = run([TO_SIGN, TO_REVIEW])
        self.assertFalse(any("sign_desk_wa_link" in s for s, _ in db.writes))
        self.assertFalse(any("/sign_desk/wa/" in c[1] for c in calls))

    def test_no_write_access_falls_back_to_plain_list(self):
        with env(SIGNDESK_MORNING_LINKS="1"), mock.patch("writes.enabled", lambda: False):
            db = FakeDB({"FROM alcovedb_2024.sign_desk_request": [TO_SIGN],
                         "Person_Accountable AS name FROM alcovedb_2024.Employee_Master": NAMES})
            with patch_all(db) as sent, mock.patch("writes.enabled", lambda: False):
                sd._reminder_run(TEN)
        self.assertFalse(any("sign_desk_wa_link" in s for s, _ in db.writes))
        self.assertTrue(sent["wa"])

    def test_waiting_for(self):
        sign, review = sd.waiting_for({"AR000166"}, [TO_SIGN, TO_REVIEW])      # another code of the same signer
        self.assertEqual([r["id"] for r in sign], ["AS-20261209-AAAA"])
        self.assertEqual(review, [])
        sign, review = sd.waiting_for({"AR001738"}, [TO_SIGN, TO_REVIEW])
        self.assertEqual((sign, [r["id"] for r in review]), ([], ["AS-20261209-BBBB"]))


if __name__ == "__main__":
    unittest.main()
