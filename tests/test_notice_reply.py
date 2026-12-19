import unittest
from unittest import mock

import features
import tracker
from features import notice_reply as nr
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"

DELEG_NOTICE = ("Hi Sourav Das,\n\nA new task has been delegated to you.\n\nTask ID: DEL-20261218-0042\n"
                "Task: Site photos\nAssigned by: Amit\nTarget date: 19-Dec-2026, 06:30 PM")
TICKET_NOTICE = "*New Support Ticket For You*\nST No: 6724\nRaiser: Amit\nTask: Printer\nPC: Pamela"
TICKET_REV = "⏰ Hi Amit! Ticket #6731 due date *Revision* by Sourav.\nNew Due: 20/12/2026 18:00"
FMS_NOTICE = "[New Task] FMS - PREPARATION OF BOQ — #142 Tower A slab (P3)"
SIGN_NOTICE = "*Sign Desk - for your signature*\n\n*Purchase order*  (AS-20261209-E6LV)\nFrom: Amit"
PC_NOTICE = "📋 *Process Change #1065* (FMS: Task Creation)\n🔧 Being changed in the FMS now"
CHECK_NOTICE = ("🌅 Good morning Amit! Your checklist for today (Sat 19 Dec): 3 open\n1. Gate check\n"
                "\nReply *DONE ALL* or the numbers (e.g. *1 3*) to mark them done.")


class ParseTests(unittest.TestCase):
    def test_parse_real_notices(self):
        self.assertEqual(nr.parse(DELEG_NOTICE), {"kind": "delegation", "refs": ["DEL-20261218-0042"]})
        self.assertEqual(nr.parse(TICKET_NOTICE), {"kind": "ticket", "refs": ["ST-6724"]})
        self.assertEqual(nr.parse(TICKET_REV)["refs"], ["ST-6731"])
        self.assertEqual(nr.parse("Your ticket ST-6800 is closed")["refs"], ["ST-6800"])
        p = nr.parse(FMS_NOTICE)
        self.assertEqual((p["kind"], p["refs"], p["fms"]), ("fms", ["142"], "FMS - PREPARATION OF BOQ"))
        p = nr.parse("FMS: Purchase\nTask: #3589 — Cement\nYour step: PD3")
        self.assertEqual((p["kind"], p["refs"], p["fms"]), ("fms", ["3589"], "Purchase"))
        self.assertEqual(nr.parse("Please update task #142")["refs"], ["142"])
        self.assertEqual(nr.parse("Pending: ESTI-581 at P4")["refs"], ["ESTI-581"])
        self.assertEqual(nr.parse(SIGN_NOTICE), {"kind": "sign_desk", "refs": ["AS-20261209-E6LV"]})
        self.assertEqual(nr.parse(PC_NOTICE), {"kind": "process_change", "refs": ["1065"]})
        self.assertEqual(nr.parse(CHECK_NOTICE)["kind"], "checklist")
        self.assertEqual(nr.parse("MOM 52: send the drawings")["refs"], ["MOM 52"])
        self.assertEqual(nr.parse("Good morning")["kind"], None)
        # the PC delegation is about the delegation, not the request
        self.assertEqual(nr.parse("Task ID: DEL-20261212-0042\nTask: [PC-1065] Implement")["kind"], "delegation")
        many = nr.parse("Overdue Delegations: 2\n1. Task ID: DEL-20261201-0001\n2. Task ID: DEL-20261202-0002")
        self.assertEqual(many["refs"], ["DEL-20261201-0001", "DEL-20261202-0002"])

    def test_intent(self):
        for t in ("done", "ho gaya", "Kaj hoye geche", "completed sir", "kar diya", "হয়ে গেছে", "हो गया"):
            self.assertEqual(nr.intent(t), "done", t)
        for t in ("need more time", "2 din aur chahiye", "kal tak ho jayega", "please extend", "somoy lagbe"):
            self.assertEqual(nr.intent(t), "more_time", t)
        for t in ("ok", "Noted", "thik ache", "👍", "ji"):
            self.assertEqual(nr.intent(t), "ack", t)
        self.assertEqual(nr.intent("not done yet"), "ask")
        self.assertEqual(nr.intent("reject this"), "reject")
        self.assertEqual(nr.intent("what is this?"), "ask")


class LookupTests(unittest.TestCase):
    def _run(self, quoted, reply, status=None):
        st = status or {"found": 1, "tasks": [{"kind": "x"}]}
        with patch_all(FakeDB()), mock.patch.object(tracker, "task_status", return_value=st) as ts:
            out = nr.run(scope("AR000143"), PHONE, "notice_reply_lookup", {"quoted": quoted, "reply": reply},
                         new_state())
        return out, ts

    def test_registered_and_prompt_merged(self):
        self.assertIn("notice_reply", [m.NAME for m in features.modules()])
        with patch_all(FakeDB()):
            self.assertIn("notice_reply_lookup", [t["name"] for t in features.tools_for(scope("AR000143"))])
        self.assertIn("notice_reply_lookup FIRST", features.prompt())

    def test_delegation_done_and_more_time(self):
        out, ts = self._run(DELEG_NOTICE, "done")
        ts.assert_called_once()
        self.assertEqual(ts.call_args[0][1:3], ("DEL-20261218-0042", "delegation"))
        self.assertEqual(out["next_tool"], "prepare_delegation_update")
        self.assertEqual(out["next_args"]["action"], "Complete")
        out, _ = self._run(DELEG_NOTICE, "2 din aur chahiye")
        self.assertEqual(out["next_args"]["action"], "Revision")
        self.assertIn("<ask", out["next_args"]["new_date"])

    def test_ticket(self):
        out, ts = self._run(TICKET_NOTICE, "ho gaya")
        self.assertEqual(ts.call_args[0][1:3], ("ST-6724", "ticket"))
        self.assertEqual((out["next_tool"], out["next_args"]["action"]), ("prepare_ticket_update", "Complete"))
        out, _ = self._run(TICKET_NOTICE, "extend please")
        self.assertEqual(out["next_args"]["action"], "Extend")

    def test_fms_done_goes_to_step_form(self):
        st = {"found": 1, "tasks": [{"kind": "FMS", "db": "fms_boq", "task_id": "142"}]}
        out, ts = self._run(FMS_NOTICE, "done", st)
        self.assertEqual(ts.call_args[0][1:4], ("142", "", "FMS - PREPARATION OF BOQ"))
        self.assertEqual(out["next_tool"], "fms_step_form")
        self.assertEqual(out["next_args"], {"db": "fms_boq", "task_id": "142"})
        out, _ = self._run(FMS_NOTICE, "more time chahiye", st)
        self.assertEqual(out["next_tool"], "reply")

    def test_ack_is_silent_and_not_looked_up(self):
        out, ts = self._run(DELEG_NOTICE, "ok")
        ts.assert_not_called()
        self.assertEqual(out["next_tool"], "stay_silent")

    def test_sign_desk_pc_checklist(self):
        out, ts = self._run(SIGN_NOTICE, "reject, wrong amount")
        ts.assert_not_called()
        self.assertEqual((out["next_tool"], out["next_args"]["ref"]), ("prepare_signdesk_reject", "AS-20261209-E6LV"))
        out, _ = self._run(SIGN_NOTICE, "send me the sign link")
        self.assertEqual(out["next_tool"], "prepare_signdesk_sign_link")
        out, _ = self._run(PC_NOTICE, "kab tak hoga?")
        self.assertEqual((out["next_tool"], out["next_args"]), ("process_change_track", {"task_id": 1065}))
        out, _ = self._run(CHECK_NOTICE, "done all")
        self.assertEqual(out["next_tool"], "daily_checklist_nudge_done")

    def test_no_reference(self):
        out, ts = self._run("Good morning team", "done")
        ts.assert_not_called()
        self.assertEqual((out["notice_kind"], out["next_tool"]), ("unknown", "reply"))

    def test_lookup_error_is_not_fatal(self):
        with patch_all(FakeDB()), mock.patch.object(tracker, "task_status", side_effect=RuntimeError("db down")):
            out = nr.lookup(scope("AR000143"), {"quoted": DELEG_NOTICE, "reply": "done"})
        self.assertEqual(out["task_status"]["found"], 0)
        self.assertEqual(out["next_tool"], "prepare_delegation_update")


if __name__ == "__main__":
    unittest.main()
