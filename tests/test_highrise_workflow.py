import os
import tempfile
import unittest
from unittest import mock

import tasks
from features import highrise_workflow as W


def _scope(code, name="X"):
    return tasks.Scope({"emp_code": code, "name": name, "aliases": []}, [code])


ITEM = {"Transaction_id": 500, "Token_id": 90, "Status": 0, "ToCat_Id": 35, "to_userid": 57, "Map_Id": 3,
        "GUID": 504, "Ref_Id": 8874, "DocType_Id": 2, "Workflow": "WO Approval", "Project": "SANGAM",
        "SrNo": "4452", "DisplayName": "SADHU RAM", "Description": "WO 4452", "Category": "WO DIR"}
MAP3 = [{"Map_Level": 1, "To_CatID": 33, "Category": "WO Executive", "Doc_Mandatory": 0, "Allow_SendBack": 1},
        {"Map_Level": 2, "To_CatID": 34, "Category": "WO Manager", "Doc_Mandatory": 0, "Allow_SendBack": 1},
        {"Map_Level": 3, "To_CatID": 35, "Category": "WO DIR", "Doc_Mandatory": 0, "Allow_SendBack": 1}]


class HighRiseWorkflow(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w") as f:
            f.write("highrise_user_id,highrise_user,emp_code,note\n57,yss,AR000979,t\n332,AKS,AR000582,t\n")
        self.p = mock.patch.object(W, "LINKS_FILE", self.path)
        self.p.start()
        W._LINKS["mtime"] = None

    def tearDown(self):
        self.p.stop()
        os.unlink(self.path)

    def test_identities_self_ea_and_unlinked(self):
        self.assertEqual([(i["user"], i["for"]) for i in W.identities(_scope("AR000979"))], [("yss", "")])
        # Pamela Nath Dutta is Yashaswi Shroff's EA
        self.assertEqual([(i["user"], i["for"]) for i in W.identities(_scope("AR002183"))],
                         [("yss", "Yashaswi Shroff")])
        self.assertEqual(W.identities(_scope("AR001716")), [])
        self.assertFalse(W.linked(_scope("AR001716")))

    def test_unlinked_person_refused(self):
        with mock.patch.object(W.highrise_direct, "configured", return_value=True):
            with self.assertRaises(tasks.ScopeError):
                W.run(_scope("AR001716"), "91", "highrise_inbox", {}, {})

    def test_plan_last_level_is_final_and_send_back(self):
        with mock.patch.object(W, "_map", return_value=MAP3):
            self.assertEqual(W._plan(ITEM, "approve")[:2], (0, 0))
            self.assertIn("FINAL", W._plan(ITEM, "approve")[2])
            self.assertIn("WO Manager", W._plan(ITEM, "send_back")[2])

    def test_plan_next_level_single_user_and_doc_needed(self):
        item = dict(ITEM, ToCat_Id=34)
        with mock.patch.object(W, "_map", return_value=MAP3), \
             mock.patch.object(W, "_users_in_cat", return_value=[{"uid": 57, "name": "yss"}]):
            self.assertEqual(W._plan(item, "approve")[:2], (35, 57))
        doc = [dict(l) for l in MAP3]
        doc[2]["Doc_Mandatory"] = 1
        with mock.patch.object(W, "_map", return_value=doc), mock.patch.object(W, "_doc_count", return_value=0):
            with self.assertRaises(tasks.ScopeError):
                W._plan(item, "approve")

    def test_prepare_needs_item_in_inbox_and_remark(self):
        sc = _scope("AR000979")
        with mock.patch.object(W.highrise_direct, "configured", return_value=True), \
             mock.patch.object(W, "_inbox", return_value=[]):
            with self.assertRaises(tasks.ScopeError):
                W.run(sc, "91", "highrise_prepare_action", {"transaction_ids": [500], "action": "approve"}, {})
            with self.assertRaises(tasks.ScopeError):
                W.run(sc, "91", "highrise_prepare_action", {"transaction_ids": [500], "action": "send_back"}, {})

    def test_prepare_proposes_and_act_calls_procedure(self):
        sc = _scope("AR002183", "Pamela Nath Dutta")
        proposed = {}
        with mock.patch.object(W.highrise_direct, "configured", return_value=True), \
             mock.patch.object(W, "_inbox", return_value=[ITEM]), mock.patch.object(W, "_map", return_value=MAP3), \
             mock.patch.object(W.features, "propose",
                               side_effect=lambda phone, mod, verb, params, summary, actor: proposed.update(
                                   params=params, summary=summary, actor=actor) or {"status": "awaiting"}):
            W.run(sc, "91", "highrise_prepare_action", {"transaction_ids": [500], "action": "approve"}, {})
        self.assertIn("FINAL", proposed["summary"])
        self.assertIn("for Yashaswi Shroff", proposed["summary"])
        calls = []
        with mock.patch.object(W.highrise_direct, "configured", return_value=True), \
             mock.patch.object(W, "_inbox", return_value=[ITEM]), \
             mock.patch.object(W.highrise_direct, "token_process", side_effect=lambda *a, **k: calls.append((a, k))), \
             mock.patch.object(W.highrise_direct, "rows", return_value=[{"Status": 1}]):
            out = W._act(proposed["params"], proposed["actor"], "91")
        self.assertEqual(len(calls), 1)
        a, k = calls[0]
        self.assertEqual(a[:3], (500, 1, "yss"))
        self.assertIn("WhatsApp: Pamela Nath Dutta AR002183 for Yashaswi Shroff", a[3])
        self.assertEqual((k["to_cat"], k["to_user"], k["guid"]), (0, 0, 504))
        self.assertIn("✓", out)

    def test_act_skips_item_no_longer_waiting(self):
        params = {"steps": [{"tid": 500, "uid": 57, "user": "yss", "for": "", "to_cat": 0, "to_user": 0,
                             "guid": 504, "status": 1, "action": "approve"}], "remark": "", "by": "Y", "code": "AR000979"}
        with mock.patch.object(W.highrise_direct, "configured", return_value=True), \
             mock.patch.object(W, "_inbox", return_value=[]), \
             mock.patch.object(W.highrise_direct, "token_process") as tp:
            out = W._act(params, {"emp_code": "AR000979", "name": "Y", "aliases": []}, "91")
        tp.assert_not_called()
        self.assertIn("no longer waiting", out)

    def test_full_access_sees_all_and_acts_as_own_user(self):
        with open(self.path, "a") as f:
            f.write("27,santanu,AR000063,t\n")
        W._LINKS["mtime"] = None
        self.assertTrue(W.full(_scope("AR000063")))
        self.assertTrue(W.linked(_scope("AR002251")))          # full access, no HighRise user: view only
        self.assertFalse(W.full(_scope("AR000979")))
        seen = []
        with mock.patch.object(W.highrise_direct, "configured", return_value=True), \
             mock.patch.object(W, "_inbox", side_effect=lambda uids, *a, **k: seen.append(uids) or [ITEM]):
            out = W.run(_scope("AR002251"), "91", "highrise_inbox", {}, {})
            self.assertIsNone(seen[-1])                         # every item
            self.assertIn("view only", " ".join(out["highrise_users"]))
            with self.assertRaises(tasks.ScopeError):           # cannot act without a HighRise user
                W.run(_scope("AR002251"), "91", "highrise_prepare_action",
                      {"transaction_ids": [500], "action": "approve"}, {})
        proposed = {}
        with mock.patch.object(W.highrise_direct, "configured", return_value=True), \
             mock.patch.object(W, "_inbox", return_value=[ITEM]), mock.patch.object(W, "_map", return_value=MAP3), \
             mock.patch.object(W.features, "propose", side_effect=lambda phone, mod, verb, params, summary, actor:
                               proposed.update(params=params, actor=actor) or {}):
            W.run(_scope("AR000063", "Santanu Bhattacharya"), "91", "highrise_prepare_action",
                  {"transaction_ids": [500], "action": "approve"}, {})
        step = proposed["params"]["steps"][0]
        self.assertEqual((step["user"], step["full"]), ("santanu", True))
        calls = []
        with mock.patch.object(W.highrise_direct, "configured", return_value=True), \
             mock.patch.object(W, "_inbox", return_value=[ITEM]), \
             mock.patch.object(W.highrise_direct, "token_process", side_effect=lambda *a, **k: calls.append(a)), \
             mock.patch.object(W.highrise_direct, "rows", return_value=[{"Status": 1}]):
            W._act(proposed["params"], proposed["actor"], "91")
        self.assertEqual(calls[0][2], "santanu")
        self.assertIn("full access", calls[0][3])

    def test_token_process_is_fixed_statement(self):
        cur = mock.MagicMock()
        cur.nextset.return_value = None
        conn = mock.MagicMock()
        conn.cursor.return_value = cur
        with mock.patch.object(W.highrise_direct, "_connect", return_value=conn):
            W.highrise_direct.token_process(5, 1, "yss", "ok'; DROP TABLE x --", to_cat=3)
        sql, params = cur.execute.call_args[0]
        self.assertTrue(sql.startswith("EXEC H2KAdmin.dbo.SP_WEB_Token_Process"))
        self.assertNotIn("DROP", sql)
        self.assertEqual(params[:4], (5, "ok'; DROP TABLE x --", 1, "yss"))
        with self.assertRaises(W.highrise_direct.HighRiseError):
            W.highrise_direct.token_process(5, 3, "yss", "x")


if __name__ == "__main__":
    unittest.main()
