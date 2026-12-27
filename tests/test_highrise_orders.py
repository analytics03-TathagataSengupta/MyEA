import datetime as dt
import os
import tempfile
import unittest
from unittest import mock

import highrise_direct
import highrise_writes_orders as HWO
import tasks
from features import highrise_indent as I
from features import highrise_orders as O
from features import highrise_workflow as W


def _scope(code, name="X"):
    return tasks.Scope({"emp_code": code, "name": name, "aliases": []}, [code])


PROJ = [{"ProjNo": 16, "ProjNm": "NEW KOLKATA - SANGAM", "Startdt": "2015-01-01"}]
RATE = {"RMDetail_Id": 70654, "Material_Id": 500, "Material": "Signage", "Unit": "Nos", "Supplier_Id": 1097,
        "Supplier": "ACME SIGNS", "Net_Rate": 350, "Discount": 0, "ConvF": 1, "TaxScheme_id": 12,
        "TaxScheme": "GST 18%", "TaxPct": 18, "RMDetail_Date": "2026-12-24", "Approved_By": "deepak.singh"}
REQ = {"Requisition_Id": 9001, "ReqH_id": 1, "ReqSr_no": "IND/16/101", "Material_Id": 500, "Material": "Signage",
       "Unit": "Nos", "TaskNo": 700, "Task": "Finishes", "Approved_Qty": 10, "Requirement_Date": "2027-01-10",
       "Spec": "acrylic", "Days": 2}
TERMS = [(1, "Terms & Conditions :", "HSN/SAC Code must be given"), (3, "Payment Terms :", "Within 90 days"),
         (4, "Delivery Schedule :", "Material to be delivered by ."), (64, "Unloading :", "By Vendor")]
SOON = (dt.date.today() + dt.timedelta(days=7)).isoformat()


class HighRiseOrders(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w") as f:
            f.write("highrise_user_id,highrise_user,emp_code,note\n57,yss,AR000979,t\n")
        self.rates = [RATE]
        self.reqs = [REQ]
        self.p = [mock.patch.object(W, "LINKS_FILE", self.path),
                  mock.patch.object(highrise_direct, "configured", return_value=True),
                  mock.patch.object(I, "_user_projects", return_value=PROJ),
                  mock.patch.object(I, "has_page", return_value=True),
                  mock.patch.object(O, "_rates", side_effect=lambda *a, **k: self.rates),
                  mock.patch.object(O, "_ready", side_effect=lambda *a, **k: self.reqs),
                  mock.patch.object(O, "_gst", return_value=(14, "19COMPANY", "19PARTY")),
                  mock.patch.object(O, "_terms", return_value=TERMS),
                  mock.patch.object(O, "has_workflow", return_value=True),
                  mock.patch.object(O, "can_send", return_value=True)]
        for p in self.p:
            p.start()
        W._LINKS["mtime"] = None

    def tearDown(self):
        for p in self.p:
            p.stop()
        os.unlink(self.path)

    def _prepare(self, scope=None, line=None, **extra):
        args = {"project_id": 16, "lines": [{"rate_id": 70654, "requisition_id": 9001, **(line or {})}],
                "delivery_date": SOON, "deliver_at": "Sangam site", **extra}
        with mock.patch.object(O.features, "propose", side_effect=lambda ph, n, v, p, s, a: (v, p, s)):
            return O.run(scope or _scope("AR000979"), "91", "highrise_prepare_po", args, {})

    def test_unlinked_refused(self):
        with self.assertRaises(tasks.ScopeError):
            O.run(_scope("AR001716"), "91", "highrise_po_ready", {"project": "16"}, {})
        self.assertFalse(O.TOOLS[0]["who"](_scope("AR001716")))

    def test_no_raise_po_right_refused(self):
        with mock.patch.object(I, "has_page", return_value=False):
            with self.assertRaises(tasks.ScopeError):
                O.run(_scope("AR000979"), "91", "highrise_po_ready", {"project": "16"}, {})

    def test_ready_lists_rates_and_indents(self):
        out = O.run(_scope("AR000979"), "91", "highrise_po_ready", {"project": "16"}, {})
        self.assertEqual(out["rates"][0]["rate_id"], 70654)
        self.assertEqual(out["indents"][0]["requisition_id"], 9001)
        self.rates = []
        out = O.run(_scope("AR000979"), "91", "highrise_po_ready", {"project": "16"}, {})
        self.assertIn("cannot be typed", out["note"])

    def test_prepare_summary_and_ea_acts_for_director(self):
        verb, params, summary = self._prepare(line={"qty": 4}, remark="Tower 2")
        self.assertEqual(verb, "po")
        self.assertEqual(params["uid"], 57)
        self.assertIn("RAISE PO", summary)
        self.assertIn("ACME SIGNS", summary)
        self.assertIn("1,400.00", summary)                      # 4 x 350
        self.assertIn("at Sangam site", summary)
        self.assertIn("PO Approval workflow", summary)
        _, _, summary = self._prepare(_scope("AR002183"))       # Pamela: YSS's EA
        self.assertIn("as yss for Yashaswi Shroff", summary)

    def test_bad_inputs_refused(self):
        for line, extra in (({"qty": 11}, {}), ({"qty": 0}, {}), ({"rate_id": 1}, {}),
                            ({}, {"deliver_at": ""}), ({}, {"delivery_date": "2020-01-01"})):
            with self.assertRaises(tasks.ScopeError, msg=(line, extra)):
                self._prepare(line=line, **extra)

    def test_material_mismatch_and_two_suppliers_refused(self):
        self.reqs = [{**REQ, "Material_Id": 501, "Material": "Paint"}]
        with self.assertRaises(tasks.ScopeError):
            self._prepare()
        self.reqs = [REQ, {**REQ, "Requisition_Id": 9002}]
        self.rates = [RATE, {**RATE, "RMDetail_Id": 70655, "Supplier_Id": 2, "Supplier": "OTHER"}]
        with self.assertRaises(tasks.ScopeError):
            O.run(_scope("AR000979"), "91", "highrise_prepare_po",
                  {"project_id": 16, "delivery_date": SOON, "deliver_at": "site",
                   "lines": [{"rate_id": 70654, "requisition_id": 9001}, {"rate_id": 70655, "requisition_id": 9002}]},
                  {})

    def test_no_tax_scheme_refused(self):
        self.rates = [{**RATE, "TaxScheme_id": 0}]
        with self.assertRaises(tasks.ScopeError):
            self._prepare()

    def test_po_rechecks_saves_and_sends(self):
        _, params, _ = self._prepare(line={"qty": 4}, payment_terms="50% advance")
        with mock.patch.object(HWO, "create_po", return_value=(88001, "PO/16/55")) as cp, \
                mock.patch.object(HWO, "send_po_for_approval", return_value=-2) as sp, \
                mock.patch.object(O, "_q", side_effect=[[{"PODetail_Id": 5}], [{"PO_Status": -2, "Token_Id": 777}]]):
            out = O._po(params, {"emp_code": "AR000979", "name": "Yashaswi Shroff"}, "91")
        self.assertIn("PO/16/55", out)
        self.assertIn("sent into the PO Approval workflow", out)
        a, kw = cp.call_args
        self.assertEqual(a[:5], (16, 1097, 14, "19COMPANY", "19PARTY"))
        self.assertIn("[WhatsApp: X AR000979]", a[7])
        self.assertEqual(a[8], "yss")
        line = a[9][0]
        self.assertEqual((line["rmdetail_id"], line["rate"], line["reqs"]), (70654, "350", [(9001, "4.0000")]))
        terms = dict(a[10])
        self.assertTrue(terms[4].startswith("Material to be delivered by "))
        self.assertEqual(terms[3], "50% advance")
        self.assertEqual(sp.call_args[0][:3], (88001, [5], "yss"))

    def test_po_not_sent_without_workflow_or_right(self):
        _, params, _ = self._prepare()
        actor = {"emp_code": "AR000979", "name": "Yashaswi Shroff"}
        for patch, text in ((("has_workflow", False), "no PO approval workflow"), (("can_send", False), "no PO approve")):
            with mock.patch.object(O, patch[0], return_value=patch[1]), \
                    mock.patch.object(HWO, "create_po", return_value=(88001, "PO/16/55")), \
                    mock.patch.object(HWO, "send_po_for_approval") as sp, \
                    mock.patch.object(O, "_q", return_value=[{"PODetail_Id": 5}]):
                out = O._po(params, actor, "91")
            self.assertIn(text, out)
            sp.assert_not_called()

    def test_po_refused_on_yes_when_indent_gone_or_rollback(self):
        _, params, _ = self._prepare()
        actor = {"emp_code": "AR000979", "name": "Yashaswi Shroff"}
        self.reqs = []
        with mock.patch.object(HWO, "create_po") as cp:
            out = O._po(params, actor, "91")
        self.assertIn("not saved", out)
        cp.assert_not_called()
        self.reqs = [REQ]
        with mock.patch.object(HWO, "create_po", return_value=(88001, "PO/16/55")), \
                mock.patch.object(HWO, "send_po_for_approval") as sp, mock.patch.object(O, "_q", return_value=[]):
            out = O._po(params, actor, "91")
        self.assertIn("not saved", out)
        sp.assert_not_called()


class HighRiseOrderWrites(unittest.TestCase):
    def test_po_xml(self):
        x = HWO.po_xml([{"srno": 1, "material_id": 500, "rate": "350", "discount": "0", "rmdetail_id": 70654,
                         "spec": 'a "b" <c>', "reqs": [(9001, "4"), (9002, "1.5")]}], [(4, "by 1/1 & site")])
        self.assertIn('<d s="1" m="500" r="350.0000" k="0.00" rm="70654" p=\'a "b" &lt;c&gt;\' q="0" '
                      'n="5.5000" t="0"/>', x)
        self.assertIn('q="9001" n="4.0000" t="1"', x)
        self.assertIn('<c h="4" q="1">by 1/1 &amp; site</c>', x)

    def test_create_po_params_and_errors(self):
        line = {"srno": 1, "material_id": 500, "rate": "350", "discount": "0", "rmdetail_id": 70654, "spec": "",
                "reqs": [(9001, "4")]}
        args = (16, 1097, 14, "C", "P", dt.date(2027, 4, 1), dt.date(2027, 1, 5), "r", "yss", [line], [(4, "t")])
        with mock.patch.object(HWO, "_run_all", return_value=[{"PO_No_Out": 88001, "PO_SrNo_Out": "55",
                                                               "PO_IsError": 0, "PO_Error": ""}]) as ra:
            self.assertEqual(HWO.create_po(*args), (88001, "55"))
        db, stmt, params = ra.call_args[0]
        self.assertEqual(stmt.count("%s") + stmt.count("%d"), len(params))
        self.assertIn("Sp_POGenerate_New1", stmt)
        with mock.patch.object(HWO, "_run_all", return_value=[{"PO_No_Out": 0, "PO_IsError": 1, "PO_Error": "bad"}]):
            with self.assertRaises(highrise_direct.HighRiseError):
                HWO.create_po(*args)
        with self.assertRaises(highrise_direct.HighRiseError):
            HWO.create_po(*args[:9], [{**line, "rate": "0"}], args[10])

    def test_send_po_for_approval(self):
        with mock.patch.object(HWO, "_run_all", return_value=[{"Send_Error": "", "Send_Status": -2}]) as ra:
            self.assertEqual(HWO.send_po_for_approval(88001, [5, 6], "yss"), -2)
        params = ra.call_args[0][2]
        self.assertEqual(params[0], "5,6")
        self.assertEqual(params[3], "POApprovalWorkFlow88001.pdf")
        with mock.patch.object(HWO, "_run_all", return_value=[{"ErrMsg": "No rights"}, {"Send_Status": -99}]):
            with self.assertRaises(highrise_direct.HighRiseError):
                HWO.send_po_for_approval(88001, [5], "yss")


if __name__ == "__main__":
    unittest.main()
