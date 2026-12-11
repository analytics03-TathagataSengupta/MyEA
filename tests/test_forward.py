import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import actions
import config
import features.forward as m
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919876543210"
ME = scope("AR000143", "Ritu Das")
DEST = {"Employee_Master": [{"name": "Yashaswi Shroff", "wa": "9830099999"}]}


def find_one(q, scope=None):
    if "self" in q:
        return {"code": "AR000143", "name": "Ritu Das"}
    return {"code": "AR000166", "name": "Yashaswi Shroff"}


class ForwardTest(unittest.TestCase):
    def setUp(self):
        self.p = [mock.patch.object(actions, "find_one", find_one),
                  mock.patch.object(m, "_last_answer", lambda ph: "You have 3 pending tasks today.")]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def test_prepare_and_send(self):
        db = FakeDB(DEST)
        with patch_all(db) as sent:
            out = m.run(ME, PHONE, "fwd_prepare", {"to_person": "Yashaswi", "what": "both",
                                                   "note": "Please see"}, new_state())
            self.assertEqual(out["status"], "awaiting_confirmation")
            self.assertEqual(sent["wa"], [])                         # nothing before YES
            pend = sent["store"]["pending." + PHONE]
            self.assertEqual(pend["action"], "feat:forward:send")
            self.assertNotIn("9830099999", pend["summary"])          # number never shown
            msg = actions.execute(PHONE)
        self.assertEqual(msg, "Sent to Yashaswi Shroff.")
        to, text = sent["wa"][0]
        self.assertEqual(to, "919830099999")
        self.assertTrue(text.startswith("📨 From Ritu Das (AR000143) via Alcove Assistant:"))
        self.assertIn("Please see\n\nYou have 3 pending tasks today.", text)
        self.assertEqual(sent["store"]["fwd.count.AR000143"]["n"], 1)
        self.assertIn("Mobile_Official", db.queries[-1])

    def test_daily_limit(self):
        with patch_all(FakeDB(DEST)) as sent, mock.patch.dict(os.environ, {"FWD_DAILY_MAX": "2"}):
            sent["store"]["fwd.count.AR000143"] = {"date": tasks.now().date().isoformat(), "n": 2}
            with self.assertRaises(tasks.ScopeError):
                m.prepare(ME, PHONE, "Yashaswi", "last_answer")
            self.assertIn("Not sent", m._send({"to": "AR000166", "text": "x"}, "AR000143", PHONE))
            sent["store"]["fwd.count.AR000143"] = {"date": "2026-01-01", "n": 9}       # yesterday's count
            m.prepare(ME, PHONE, "Yashaswi", "last_answer")

    def test_refusals(self):
        with patch_all(FakeDB(DEST)):
            with self.assertRaises(tasks.ScopeError):
                m.prepare(ME, PHONE, "self", "last_answer")
            with self.assertRaises(tasks.ScopeError):
                m.prepare(ME, PHONE, "Yashaswi", "note", note="")
            with self.assertRaises(tasks.ScopeError):
                m.prepare(ME, PHONE, "Yashaswi", "anything")
        with patch_all(FakeDB()):                                   # inactive / no number
            with self.assertRaises(tasks.ScopeError):
                m.prepare(ME, PHONE, "Yashaswi", "last_answer")
        with patch_all(FakeDB(DEST)), mock.patch.object(m, "_last_answer", lambda ph: ""):
            with self.assertRaises(tasks.ScopeError):
                m.prepare(ME, PHONE, "Yashaswi", "last_answer")

    def test_pdf_when_bot_keeps_it(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            (base / "state" / "last_pdf").mkdir(parents=True)
            (base / "state" / "last_pdf" / "x.pdf").write_bytes(b"%PDF-1.4")
            with mock.patch.object(config, "DB_PATH", base / "state" / "assistant.db"), patch_all(FakeDB(DEST)) as sent:
                sent["store"]["last_pdf." + PHONE] = {"path": "last_pdf/x.pdf", "name": "Tasks.pdf", "at": time.time()}
                m.prepare(ME, PHONE, "Yashaswi", "last_answer", include_pdf=True)
                self.assertIn("• PDF: Tasks.pdf", sent["store"]["pending." + PHONE]["summary"])
                actions.execute(PHONE)
            self.assertEqual(sent["docs"], [("919830099999", "Tasks.pdf")])
            # a path outside state/ is never used
            with mock.patch.object(config, "DB_PATH", base / "state" / "assistant.db"), patch_all(FakeDB(DEST)) as sent:
                sent["store"]["last_pdf." + PHONE] = {"path": "../../etc/passwd", "name": "p", "at": time.time()}
                self.assertIsNone(m._last_pdf(PHONE))

    def test_no_pdf_today_says_so(self):
        with patch_all(FakeDB(DEST)) as sent:
            m.prepare(ME, PHONE, "Yashaswi", "last_answer", include_pdf=True)
        self.assertIn("No PDF", sent["store"]["pending." + PHONE]["summary"])


if __name__ == "__main__":
    unittest.main()
