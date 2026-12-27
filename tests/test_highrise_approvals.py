import os
import tempfile
import unittest
from unittest import mock

import highrise_direct
import highrise_writes_approvals as hwa
import tasks
from features import highrise_approvals as A
from features import highrise_indent as I
from features import highrise_workflow as W


def _scope(code, name="X"):
    return tasks.Scope({"emp_code": code, "name": name, "aliases": []}, [code])


PROJ = [{"ProjNo": 97, "ProjNm": "NEW KOLKATA - X", "Startdt": "2015-01-01"}]
BILL = {"RA_BillNo": 20725, "RABill_SrNo": 1, "Proj_No": 97, "Project": "NEW KOLKATA - X", "WO_No": 9001,
        "WO_SrNo": 99, "Cont_No": 58, "Contractor": "Stylo", "Bill_no": "INV/26-27/2397",
        "BillDate": "2026-12-21 00:00:00", "Actual_Date": "2026-12-21 00:00:00", "Tot_amt": 8000.16, "Ret_Amt": 0,
        "TDS_Amt": 80, "Advance_Recovery": 0, "Debits": 0, "Credits": 0, "Mat_Amt": 0, "Others": 0,
        "Service_Tax": 0, "WCT_Amt": 0, "Service_Tax_Receiver": 0, "Remark": "old note", "Token_id": 0,
        "EnteredBy": "wrick", "Days": 1, "WCs": 1, "CrAc": 753}


class HighRiseRABillApprove(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w") as f:
            f.write("highrise_user_id,highrise_user,emp_code,note\n57,yss,AR000979,t\n")
        self.p = [mock.patch.object(W, "LINKS_FILE", self.path),
                  mock.patch.object(highrise_direct, "configured", return_value=True),
                  mock.patch.object(I, "_user_projects", return_value=PROJ),
                  mock.patch.object(I, "has_page", return_value=True),
                  mock.patch.object(A, "_pending", return_value=[dict(BILL)])]
        for p in self.p:
            p.start()
        W._LINKS["mtime"] = None

    def tearDown(self):
        for p in self.p:
            p.stop()
        os.unlink(self.path)

    def _prep(self, scope=None, ids=(20725,), **kw):
        with mock.patch.object(A.features, "propose", side_effect=lambda ph, n, v, p, s, a: (v, p, s)):
            return A.run(scope or _scope("AR000979"), "91", "highrise_prepare_ra_bill_approval",
                         {"ra_bill_ids": list(ids), **kw}, {})

    def test_unlinked_refused(self):
        self.assertFalse(A.TOOLS[0]["who"](_scope("AR001716")))
        with self.assertRaises(tasks.ScopeError):
            A.run(_scope("AR001716"), "91", "highrise_ra_bills_to_approve", {}, {})

    def test_list(self):
        out = A.run(_scope("AR000979"), "91", "highrise_ra_bills_to_approve", {"contractor": "stylo"}, {})
        self.assertEqual(out["ra_bills"][0]["ra_bill_id"], 20725)
        self.assertNotIn("blocked", out["ra_bills"][0])

    def test_prepare_summary_and_ea(self):
        verb, params, summary = self._prep(remark="ok to pay")
        self.assertEqual(verb, "approve_ra")
        self.assertEqual(params["ids"], [20725])
        self.assertIn("APPROVE RA BILL", summary)
        self.assertIn("₹8,000.16", summary)
        self.assertIn("Accounts", summary)
        _, _, summary = self._prep(_scope("AR002183"))            # Pamela: YSS's EA
        self.assertIn("as yss for Yashaswi Shroff", summary)

    def test_refusals(self):
        with mock.patch.object(I, "has_page", return_value=False):
            with self.assertRaises(tasks.ScopeError):
                self._prep()
        with mock.patch.object(A, "_pending", return_value=[]):
            with self.assertRaises(tasks.ScopeError):
                self._prep()
        for bad in ({"Token_id": 5}, {"WCs": 0}, {"CrAc": 0}):
            with mock.patch.object(A, "_pending", return_value=[{**BILL, **bad}]):
                with self.assertRaises(tasks.ScopeError):
                    self._prep()
        with self.assertRaises(tasks.ScopeError):
            self._prep(ids=list(range(1, 12)))
        with self.assertRaises(tasks.ScopeError):
            self._prep(ids=[])

    def test_approve_rechecks_and_passes_stored_values(self):
        _, params, _ = self._prep()
        with mock.patch.object(hwa, "approve_ra_bill", return_value=("JV - 12", 99)) as ap:
            out = A._approve_ra(params, {"emp_code": "AR000979", "name": "Yashaswi Shroff"}, "91")
        self.assertIn("✓ RA bill 1 of WO 99", out)
        self.assertIn("JV - 12", out)
        a, kw = ap.call_args
        self.assertEqual(a[:3], (20725, 97, 58))
        self.assertEqual(a[7:10], ("INV/26-27/2397", "2026-12-21 00:00:00", "yss"))
        self.assertTrue(kw["remark"].startswith("old note"))
        self.assertIn("[WhatsApp: X AR000979]", kw["remark"])
        # right gone by YES time, or bill approved meanwhile: nothing written
        with mock.patch.object(I, "has_page", return_value=False), mock.patch.object(hwa, "approve_ra_bill") as ap:
            out = A._approve_ra(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        ap.assert_not_called()
        self.assertIn("not approved", out)
        with mock.patch.object(A, "_pending", return_value=[]), mock.patch.object(hwa, "approve_ra_bill") as ap:
            out = A._approve_ra(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        ap.assert_not_called()
        self.assertIn("✗", out)
        with mock.patch.object(hwa, "approve_ra_bill") as ap:
            out = A._approve_ra(params, {"emp_code": "AR001716", "name": "Y"}, "91")
        ap.assert_not_called()

    def test_refusal_text_shown(self):
        _, params, _ = self._prep()
        with mock.patch.object(hwa, "approve_ra_bill",
                               side_effect=highrise_direct.HighRiseError("HighRise refused: year locked")):
            out = A._approve_ra(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        self.assertIn("year locked", out)


class RABillWrite(unittest.TestCase):
    def test_fixed_statement_typed_params_and_error_output(self):
        with mock.patch.object(highrise_direct, "_run_out",
                               return_value={"IsError": 0, "ErrorMessage": "", "VNo": "JV - 5", "Voucher_Id": 77}) as ro:
            self.assertEqual(hwa.approve_ra_bill(20725, 97, 58, 0, 0, 0, 0, "B/1", "2026-12-21 00:00:00", "yss",
                                                 remark="r"), ("JV - 5", 77))
        db, stmt, params, key = ro.call_args[0]
        self.assertEqual((db, key), ("HighriseContracting", "IsError"))
        self.assertIn("EXEC HighriseContracting.dbo.sp_WebApproveRABill", stmt)
        self.assertEqual(params[:3], (58, 97, 20725))
        self.assertEqual(params[7:10], ("r", "yss", "B/1"))
        with mock.patch.object(highrise_direct, "_run_out",
                               return_value={"IsError": 1, "ErrorMessage": "This Bill is already approved."}):
            with self.assertRaisesRegex(highrise_direct.HighRiseError, "already approved"):
                hwa.approve_ra_bill(20725, 97, 58, 0, 0, 0, 0, "B/1", None, "yss")
        with self.assertRaises(highrise_direct.HighRiseError):
            hwa.approve_ra_bill(20725, 97, 58, 0, 0, 0, 0, "B/1", None, "")


if __name__ == "__main__":
    unittest.main()
