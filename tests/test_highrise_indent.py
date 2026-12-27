import datetime as dt
import os
import tempfile
import unittest
from unittest import mock

import highrise_direct
import tasks
from features import highrise_indent as I
from features import highrise_workflow as W


def _scope(code, name="X"):
    return tasks.Scope({"emp_code": code, "name": name, "aliases": []}, [code])


PROJ = [{"ProjNo": 16, "ProjNm": "NEW KOLKATA - SANGAM", "Startdt": "2015-01-01"}]
EST = [{"Task_No": 700, "Task": "T-7 Waterproofing", "Under": "T-7", "Material_No": 35443, "Material": "WP compound",
        "Unit": "Packet", "Estimated": 20, "Rate": 900, "Indented": 15}]
SOON = (dt.date.today() + dt.timedelta(days=7)).isoformat()


class HighRiseIndent(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w") as f:
            f.write("highrise_user_id,highrise_user,emp_code,note\n57,yss,AR000979,t\n")
        self.p = [mock.patch.object(W, "LINKS_FILE", self.path),
                  mock.patch.object(highrise_direct, "configured", return_value=True),
                  mock.patch.object(I, "_user_projects", return_value=PROJ),
                  mock.patch.object(I, "_estimates", return_value=EST)]
        for p in self.p:
            p.start()
        W._LINKS["mtime"] = None

    def tearDown(self):
        for p in self.p:
            p.stop()
        os.unlink(self.path)

    def _prepare(self, scope, **line):
        args = {"project_id": 16, "lines": [{"task_no": 700, "material_id": 35443, "qty": 3,
                                             "required_date": SOON, **line}], "remark": "for slab"}
        with mock.patch.object(I.features, "propose", side_effect=lambda ph, n, v, p, s, a: (v, p, s)):
            return I.run(scope, "91", "highrise_prepare_indent", args, {})

    def test_unlinked_refused(self):
        with self.assertRaises(tasks.ScopeError):
            I.run(_scope("AR001716"), "91", "highrise_indent_materials", {"project": "16"}, {})
        self.assertFalse(I.TOOLS[0]["who"](_scope("AR001716")))

    def test_prepare_summary_and_ea_acts_for_director(self):
        verb, params, summary = self._prepare(_scope("AR000979"))
        self.assertEqual(verb, "create")
        self.assertIn("CREATE INDENT", summary)
        self.assertNotIn("exceeds", summary)
        self.assertEqual(params["uid"], 57)
        _, _, summary = self._prepare(_scope("AR002183"))          # Pamela: YSS's EA
        self.assertIn("as yss for Yashaswi Shroff", summary)

    def test_over_balance_warns_and_bad_inputs_refused(self):
        _, _, summary = self._prepare(_scope("AR000979"), qty=9)
        self.assertIn("exceeds the estimate balance", summary)
        for bad in ({"qty": 0}, {"required_date": "2020-01-01"}, {"material_id": 1}):
            with self.assertRaises(tasks.ScopeError):
                self._prepare(_scope("AR000979"), **bad)

    def test_zero_rate_refused(self):
        with mock.patch.object(I, "_estimates", return_value=[{**EST[0], "Rate": 0}]):
            with self.assertRaises(tasks.ScopeError):
                self._prepare(_scope("AR000979"))

    def test_create_rechecks_and_calls_fixed_write(self):
        _, params, _ = self._prepare(_scope("AR000979"))
        with mock.patch.object(highrise_direct, "create_indent", return_value=(947800, 777001)) as ci:
            out = I._create(params, {"emp_code": "AR000979", "name": "Yashaswi Shroff"}, "91")
        self.assertIn("Indent 777001", out)
        a, kw = ci.call_args
        self.assertEqual(a[:3], (16, 700, 35443))
        self.assertEqual(a[5], "yss")
        self.assertIn("[WhatsApp: X AR000979]", kw["remark"])
        # unlinked by YES time: nothing written
        with mock.patch.object(highrise_direct, "create_indent") as ci:
            out = I._create(params, {"emp_code": "AR001716", "name": "Y"}, "91")
        ci.assert_not_called()
        self.assertIn("not saved", out)


PEND = [{"ReqH_id": 946963, "ReqSr_no": 253, "Project_Id": 16, "Project": "SANGAM", "TaskNo": 700, "Task": "T-7",
         "Material_Id": 35443, "Material": "WP compound", "Unit": "Nos", "Qty": 80, "Approved": 0, "ReqStatus_Id": 1,
         "Requisition_Type": 1, "Requirement_Date": "2026-12-30", "CreatedBy": "randeep.singh", "Priority": "Urgent",
         "Spec": "", "Remark": "", "Estimated": 94, "EstApproved": 0, "Days": 10}]


class HighRiseIndentApprove(HighRiseIndent):
    test_unlinked_refused = test_prepare_summary_and_ea_acts_for_director = None
    test_over_balance_warns_and_bad_inputs_refused = test_zero_rate_refused = None
    test_create_rechecks_and_calls_fixed_write = None
    def setUp(self):
        super().setUp()
        self.q = [mock.patch.object(I, "_pending", return_value=PEND), mock.patch.object(I, "has_page", return_value=True)]
        for p in self.q:
            p.start()

    def tearDown(self):
        for p in self.q:
            p.stop()
        super().tearDown()

    def _prep(self, **item):
        with mock.patch.object(I.features, "propose", side_effect=lambda ph, n, v, p, s, a: (v, p, s)):
            return I.run(_scope("AR000979"), "91", "highrise_prepare_indent_approval",
                         {"items": [{"indent_id": 946963, **item}]}, {})

    def test_full_left_by_default_and_partial(self):
        verb, params, summary = self._prep()
        self.assertEqual(verb, "approve")
        self.assertIn("approve 80", summary)
        self.assertEqual(params["items"], [[946963, "80.0000"]])
        self.assertEqual(self._prep(qty=30)[1]["items"], [[946963, "30.0000"]])

    def test_over_left_or_estimate_or_unknown_refused(self):
        with self.assertRaises(tasks.ScopeError):
            self._prep(qty=81)
        with mock.patch.object(I, "_pending", return_value=[{**PEND[0], "EstApproved": 90}]):
            with self.assertRaises(tasks.ScopeError):
                self._prep(qty=10)
        with mock.patch.object(I, "_pending", return_value=[]):
            with self.assertRaises(tasks.ScopeError):
                self._prep()

    def test_no_page_right_refused(self):
        with mock.patch.object(I, "has_page", return_value=False):
            with self.assertRaises(tasks.ScopeError):
                self._prep()

    def test_approve_calls_fixed_write_as_linked_user(self):
        _, params, _ = self._prep(qty=30)
        with mock.patch.object(highrise_direct, "approve_indent", return_value=(1, 2)) as ap:
            out = I._approve(params, {"emp_code": "AR000979", "name": "Yashaswi Shroff"}, "91")
        self.assertIn("✓ Indent 253", out)
        a, kw = ap.call_args
        self.assertEqual((a[0], str(a[1]), a[2]), (946963, "30.0000", "yss"))
        with mock.patch.object(I, "has_page", return_value=False), \
                mock.patch.object(highrise_direct, "approve_indent") as ap:
            out = I._approve(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        ap.assert_not_called()


if __name__ == "__main__":
    unittest.main()
