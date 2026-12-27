import os
import tempfile
import unittest
from unittest import mock

import highrise_direct
import highrise_writes_edits as E
import tasks
from features import highrise_edits as H
from features import highrise_indent as I
from features import highrise_workflow as W


def _scope(code, name="X"):
    return tasks.Scope({"emp_code": code, "name": name, "aliases": []}, [code])


PROJ = [{"ProjNo": 16, "ProjNm": "NEW KOLKATA - SANGAM", "Startdt": "2015-01-01"}]
ROW = {"ReqH_id": 947300, "ReqSr_no": 776550, "Project_Id": 16, "Project": "SANGAM", "Material": "WP compound",
       "Unit": "Nos", "Qty": 12, "Approved": 0, "ReqStatus_Id": 1, "Requisition_Type": 1,
       "Requirement_Date": "2026-12-30", "CreatedBy": "randeep.singh", "Spec": "grade A", "Remark": "for slab",
       "Task": "T-7", "Lines": 0, "Days": 2}


class HighRiseEdits(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w") as f:
            f.write("highrise_user_id,highrise_user,emp_code,note\n57,yss,AR000979,t\n")
        self.p = [mock.patch.object(W, "LINKS_FILE", self.path),
                  mock.patch.object(highrise_direct, "configured", return_value=True),
                  mock.patch.object(I, "_user_projects", return_value=PROJ),
                  mock.patch.object(I, "has_page", return_value=True),
                  mock.patch.object(H, "_indents", return_value=[ROW])]
        for p in self.p:
            p.start()
        W._LINKS["mtime"] = None

    def tearDown(self):
        for p in self.p:
            p.stop()
        os.unlink(self.path)

    def _run(self, tool, args, code="AR000979"):
        with mock.patch.object(H.features, "propose", side_effect=lambda ph, n, v, p, s, a: (v, p, s)):
            return H.run(_scope(code), "91", tool, args, {})

    def test_tools_discoverable_and_unlinked_refused(self):
        self.assertTrue(all(t["who"] is W.identities for t in H.TOOLS))
        self.assertEqual(set(H.ACTIONS), {"delete", "edit"})
        with self.assertRaises(tasks.ScopeError):
            self._run("highrise_indents_to_change", {}, code="AR001716")

    def test_no_approve_right_refused(self):
        with mock.patch.object(I, "has_page", return_value=False):
            with self.assertRaises(tasks.ScopeError):
                self._run("highrise_indents_to_change", {})

    def test_list_flags_deletable(self):
        part = {**ROW, "ReqH_id": 2, "ReqStatus_Id": 2, "Approved": 5, "Lines": 1}
        wf = {**ROW, "ReqH_id": 3, "Lines": 1}
        with mock.patch.object(H, "_indents", return_value=[ROW, part, wf]):
            out = self._run("highrise_indents_to_change", {})
        flags = [i["can_delete"] for i in out["indents"]]
        self.assertEqual(flags, [True, False, False])
        self.assertIn("workflow", out["indents"][2]["delete_blocked"])

    def test_prepare_delete_summary_and_ea(self):
        verb, params, summary = self._run("highrise_prepare_indent_delete", {"indent_ids": [947300], "reason": "dup"})
        self.assertEqual(verb, "delete")
        self.assertIn("DELETE 1 indent", summary)
        self.assertEqual((params["ids"], params["uid"], params["reason"]), ([947300], 57, "dup"))
        _, _, summary = self._run("highrise_prepare_indent_delete", {"indent_ids": [947300], "reason": "dup"},
                                  code="AR002183")
        self.assertIn("as yss for Yashaswi Shroff", summary)

    def test_delete_refusals(self):
        with self.assertRaises(tasks.ScopeError):     # no reason
            self._run("highrise_prepare_indent_delete", {"indent_ids": [947300], "reason": ""})
        with self.assertRaises(tasks.ScopeError):     # not listed / no rights
            with mock.patch.object(H, "_indents", return_value=[]):
                self._run("highrise_prepare_indent_delete", {"indent_ids": [947300], "reason": "dup"})
        for bad in ({"Approved": 3, "ReqStatus_Id": 2}, {"Lines": 1}):
            with mock.patch.object(H, "_indents", return_value=[{**ROW, **bad}]):
                with self.assertRaises(tasks.ScopeError):
                    self._run("highrise_prepare_indent_delete", {"indent_ids": [947300], "reason": "dup"})
        with self.assertRaises(tasks.ScopeError):     # too many
            self._run("highrise_prepare_indent_delete", {"indent_ids": list(range(11)), "reason": "dup"})

    def test_delete_rechecks_and_calls_fixed_write(self):
        _, params, _ = self._run("highrise_prepare_indent_delete", {"indent_ids": [947300], "reason": "duplicate"})
        with mock.patch.object(E, "delete_indent", return_value=True) as d:
            out = H._delete(params, {"emp_code": "AR000979", "name": "Yashaswi Shroff"}, "91")
        self.assertIn("✓ Indent 776550", out)
        a, kw = d.call_args
        self.assertEqual(a[:2], (947300, "yss"))
        self.assertTrue(a[2].startswith("duplicate [WhatsApp: X AR000979"))
        # approved in the meantime: nothing written
        with mock.patch.object(H, "_indents", return_value=[{**ROW, "Lines": 1}]), \
                mock.patch.object(E, "delete_indent") as d:
            out = H._delete(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        d.assert_not_called()
        self.assertIn("✗", out)
        # right withdrawn / unlinked: nothing written
        with mock.patch.object(I, "has_page", return_value=False), mock.patch.object(E, "delete_indent") as d:
            H._delete(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        with mock.patch.object(E, "delete_indent") as d2:
            H._delete(params, {"emp_code": "AR001716", "name": "Y"}, "91")
        d.assert_not_called()
        d2.assert_not_called()

    def test_edit_prepare_and_write(self):
        with self.assertRaises(tasks.ScopeError):
            self._run("highrise_prepare_indent_edit", {"indent_id": 947300, "qty": 5})
        with self.assertRaises(tasks.ScopeError):
            self._run("highrise_prepare_indent_edit", {"indent_id": 947300})
        verb, params, summary = self._run("highrise_prepare_indent_edit",
                                          {"indent_id": 947300, "specification": "grade B", "remark": "urgent"})
        self.assertEqual(verb, "edit")
        self.assertIn("“grade A” → “grade B”", summary)
        with mock.patch.object(E, "edit_indent_text", return_value=True) as ed:
            out = H._edit(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        self.assertEqual(out.count("✓"), 2)
        calls = [c.args for c in ed.call_args_list]
        self.assertEqual(calls[0][:4], (947300, E.SPEC, "grade B", "yss"))
        self.assertEqual(calls[1][1], E.REMARK)
        self.assertIn("[WhatsApp:", calls[1][2])
        self.assertLessEqual(len(calls[1][2]), 255)


class WriteModule(unittest.TestCase):
    def test_delete_statement_and_row_error(self):
        with mock.patch.object(highrise_direct, "_run_out", return_value={"IsError": 0}) as ro:
            E.delete_indent(947300, "yss", "dup")
        db, stmt, params, key = ro.call_args.args
        self.assertEqual((db, key), ("HighrisePurchase", "IsError"))
        self.assertIn("Sp_Web_RequisitionApproveNew1", stmt)
        self.assertIn("@ReqStatus_Id = 5", stmt)
        self.assertEqual(params, (947300, "yss", 1, "dup", "yss", "WhatsApp"))
        with mock.patch.object(highrise_direct, "_run_out",
                               return_value={"IsError": 1, "ErrorMessage": "Requisition is approved! Can not delete"}):
            with self.assertRaisesRegex(highrise_direct.HighRiseError, "approved"):
                E.delete_indent(947300, "yss", "dup")
        for bad in (dict(reason=""), dict(requisition_type=2), dict(user="")):
            with mock.patch.object(highrise_direct, "_run_out") as ro, self.assertRaises(highrise_direct.HighRiseError):
                E.delete_indent(1, bad.get("user", "yss"), bad.get("reason", "x"), bad.get("requisition_type", 1))
            ro.assert_not_called()

    def test_edit_statement(self):
        with mock.patch.object(highrise_direct, "_run_out", return_value={"Done": 1}) as ro:
            E.edit_indent_text(5, E.REMARK, "x" * 400, "yss")
        db, stmt, params, key = ro.call_args.args
        self.assertIn("SP_ReqHeaderSpecRem_Update", stmt)
        self.assertEqual((params[0], params[1], len(params[2]), params[3]), (5, 2, 255, "yss"))
        with self.assertRaises(highrise_direct.HighRiseError):
            E.edit_indent_text(5, 3, "x", "yss")


if __name__ == "__main__":
    unittest.main()
