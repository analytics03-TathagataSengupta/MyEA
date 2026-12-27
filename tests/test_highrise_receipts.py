import datetime as dt
import decimal
import os
import tempfile
import unittest
from unittest import mock

import highrise_direct
import highrise_writes_receipts as HW
import tasks
from features import highrise_indent as I
from features import highrise_receipts as R
from features import highrise_workflow as W


def _scope(code, name="X"):
    return tasks.Scope({"emp_code": code, "name": name, "aliases": []}, [code])


PROJ = [{"ProjNo": 16, "ProjNm": "NEW KOLKATA - SANGAM", "Startdt": "2015-01-01"}]
PO = [{"PO_No": 33982, "PO_SrNo": 18192, "Po_Date": "2026-01-24 14:55:49", "PO_Status": 0, "Project_Id": 16,
       "Project": "NEW KOLKATA - SANGAM", "Startdt": "2015-01-01", "Supplier_Id": 2426, "Supplier": "Glaze",
       "State_Id": 14, "Future": 0}]
LINES = [{"PODetail_Id": 80440, "Material_No": 555, "Material": "Toughened Glass", "Unit": "Sqm", "Brand_Id": 0,
          "RawQty": 10, "Ordered": 10, "Received": 4, "ReqApproved": 10}]
STORES = [{"StoreId": 19, "Store": "SANGAM-QC STORE", "Recent": 242}, {"StoreId": 17, "Store": "GENERAL", "Recent": 5}]
CH_DATE = (dt.date.today() - dt.timedelta(days=2)).isoformat()


class HighRiseGRN(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w") as f:
            f.write("highrise_user_id,highrise_user,emp_code,note\n57,yss,AR000979,t\n")
        self.p = [mock.patch.object(W, "LINKS_FILE", self.path),
                  mock.patch.object(highrise_direct, "configured", return_value=True),
                  mock.patch.object(I, "_user_projects", return_value=PROJ),
                  mock.patch.object(I, "has_page", return_value=True),
                  mock.patch.object(R, "_pos", return_value=PO),
                  mock.patch.object(R, "_lines", return_value=LINES),
                  mock.patch.object(R, "_stores", return_value=STORES),
                  mock.patch.object(R, "_vehicle", return_value={"Vehicle_Id": 11197, "VehicleNo": "WB19L-3985"}),
                  mock.patch.object(R, "_same_challan", return_value=[]),
                  mock.patch.object(R, "_challan_rule", return_value=1)]
        for p in self.p:
            p.start()
        W._LINKS["mtime"] = None

    def tearDown(self):
        for p in self.p:
            p.stop()
        os.unlink(self.path)

    def _prepare(self, scope=None, line=None, **kw):
        args = {"po_id": 33982, "store_id": 19, "challan_no": "SSS/26-27/34", "challan_date": CH_DATE,
                "vehicle_no": "wb 19 l 3985", "lines": [{"po_line_id": 80440, "qty": 5, **(line or {})}], **kw}
        with mock.patch.object(R.features, "propose", side_effect=lambda ph, n, v, p, s, a: (v, p, s)):
            return R.run(scope or _scope("AR000979"), "91", "highrise_prepare_grn", args, {})

    def test_unlinked_or_no_right_refused(self):
        with self.assertRaises(tasks.ScopeError):
            R.run(_scope("AR001716"), "91", "highrise_grn_po", {"po": 18192}, {})
        self.assertFalse(R.TOOLS[0]["who"](_scope("AR001716")))
        with mock.patch.object(I, "has_page", return_value=False):
            with self.assertRaises(tasks.ScopeError):
                R.run(_scope("AR000979"), "91", "highrise_grn_po", {"po": 18192}, {})

    def test_po_lookup_lists_lines_and_stores(self):
        out = R.run(_scope("AR000979"), "91", "highrise_grn_po", {"po": 18192}, {})
        self.assertEqual(out["po_id"], 33982)
        self.assertEqual(out["lines"][0]["balance"], 6)
        self.assertEqual(out["stores"][0]["store_id"], 19)
        self.assertNotIn("rate", str(out).lower())

    def test_number_clash_prefers_approved(self):
        old = {**PO[0], "PO_No": 18192, "PO_SrNo": 1022, "PO_Status": 3, "Project": "TRIVENI"}
        with mock.patch.object(R, "_pos", return_value=[PO[0], old]):
            out = R.run(_scope("AR000979"), "91", "highrise_grn_po", {"po": 18192}, {})
        self.assertEqual(out["po_id"], 33982)

    def test_prepare_summary(self):
        verb, params, summary = self._prepare()
        self.assertEqual(verb, "grn")
        self.assertIn("GRN against PO 18192", summary)
        self.assertIn("SANGAM-QC STORE", summary)
        self.assertIn("Vehicle: WB19L-3985", summary)
        self.assertIn("left after this 1", summary)
        self.assertEqual(params["lines"][0]["challan_qty"], "5.0000")
        self.assertEqual(params["uid"], 57)
        _, _, summary = self._prepare(_scope("AR002183"))          # YSS's EA acts as yss
        self.assertIn("as yss for Yashaswi Shroff", summary)

    def test_refusals(self):
        bad = [dict(line={"qty": 7}),                                # over the balance (6 left)
               dict(line={"qty": 0}),
               dict(line={"po_line_id": 1}),                         # not on the PO
               dict(store_id=999),                                   # not the PO project's store
               dict(challan_no="12'; DROP"),
               dict(challan_no=""),
               dict(challan_date=(dt.date.today() + dt.timedelta(days=1)).isoformat())]
        for kw in bad:
            with self.assertRaises(tasks.ScopeError, msg=str(kw)):
                self._prepare(**kw)
        for po in ({"PO_Status": 3}, {"PO_Status": -2}, {"State_Id": 0}, {"Future": 1}):
            with mock.patch.object(R, "_pos", return_value=[{**PO[0], **po}]):
                with self.assertRaises(tasks.ScopeError, msg=str(po)):
                    self._prepare()
        with mock.patch.object(R, "_lines", return_value=[{**LINES[0], "ReqApproved": 8}]):
            with self.assertRaises(tasks.ScopeError):
                self._prepare()

    def test_duplicate_challan_refused_or_warned(self):
        dup = [{"GRN_No": 1, "GRN_SrNo": 9001, "PODetail_id": 80440, "Mat_No": 555, "Receiving_Store": 19,
                "ProjNo": 16, "ChDate": CH_DATE}]
        with mock.patch.object(R, "_same_challan", return_value=dup):
            with self.assertRaises(tasks.ScopeError):
                self._prepare()
        other = [{**dup[0], "PODetail_id": 70000}]
        with mock.patch.object(R, "_same_challan", return_value=other):
            _, _, summary = self._prepare()
        self.assertIn("already on GRN(s) 9001", summary)

    def test_unknown_vehicle_goes_to_remark(self):
        with mock.patch.object(R, "_vehicle", return_value=None):
            _, params, summary = self._prepare()
            self.assertIn("not in HighRise", summary)
            with mock.patch.object(HW, "create_grn", return_value=(181200, 4321)) as cg:
                R._grn(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        self.assertEqual(cg.call_args[1]["vehicle_id"], 0)
        self.assertIn("Vehicle wb 19 l 3985", cg.call_args[1]["remark"])

    def test_yes_rechecks_and_calls_fixed_write(self):
        _, params, _ = self._prepare(line={"rejected_qty": 1})
        with mock.patch.object(HW, "create_grn", return_value=(181200, 4321)) as cg:
            out = R._grn(params, {"emp_code": "AR000979", "name": "Yashaswi Shroff"}, "91")
        self.assertIn("✓ GRN 4321", out)
        a, kw = cg.call_args
        self.assertEqual(a[:6], (80440, 555, 2426, 19, 16, 14))
        self.assertEqual((str(a[6]), a[7], a[9]), ("5.0000", "SSS/26-27/34", "yss"))
        self.assertEqual((str(kw["rejected_qty"]), str(kw["challan_qty"]), kw["vehicle_id"]), ("1.0000", "6.0000", 11197))
        self.assertIn("[WhatsApp: X AR000979]", kw["remark"])
        # received meanwhile: re-check refuses, nothing written
        with mock.patch.object(R, "_lines", return_value=[{**LINES[0], "Received": 9}]), \
                mock.patch.object(HW, "create_grn") as cg:
            out = R._grn(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        cg.assert_not_called()
        self.assertIn("not saved", out)
        # right withdrawn / unlinked by YES time
        with mock.patch.object(I, "has_page", return_value=False), mock.patch.object(HW, "create_grn") as cg:
            R._grn(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        cg.assert_not_called()
        with mock.patch.object(HW, "create_grn") as cg:
            R._grn(params, {"emp_code": "AR001716", "name": "Y"}, "91")
        cg.assert_not_called()

    def test_error_after_commit_reports_saved_grn(self):
        _, params, _ = self._prepare()
        with mock.patch.object(HW, "create_grn", side_effect=highrise_direct.HighRiseError("HighRise refused: alert")), \
                mock.patch.object(R, "_saved_since", return_value={"GRN_No": 5, "GRN_SrNo": 4322}):
            out = R._grn(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        self.assertIn("✓ GRN 4322", out)
        with mock.patch.object(HW, "create_grn", side_effect=highrise_direct.HighRiseError("HighRise refused: x")), \
                mock.patch.object(R, "_saved_since", return_value=None):
            out = R._grn(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        self.assertIn("✗ Toughened Glass", out)


class GRNWrite(unittest.TestCase):
    def test_fixed_statement_typed_params(self):
        with mock.patch.object(highrise_direct, "_run_out", return_value={"GRN_No": 181200, "GRN_SrNo": 4321}) as ro:
            self.assertEqual(HW.create_grn(80440, 555, 2426, 19, 16, 14, decimal.Decimal("5"), "SSS/1",
                                           dt.date(2026, 12, 20), "yss", rejected_qty=1, vehicle_id=11197),
                             (181200, 4321))
        db, stmt, params, key = ro.call_args[0]
        self.assertEqual((db, key), ("HighrisePurchase", "GRN_No"))
        self.assertIs(stmt, HW._CREATE_GRN)
        self.assertEqual(stmt.count("%"), len(params))
        self.assertIn("EXEC HighrisePurchase.dbo.SP_GRN_InsertUpdate", stmt)
        self.assertEqual(str(params[12]), "6.0000")                  # challan qty = accepted + rejected
        for bad in (dict(qty=0), dict(state_id=0), dict(challan_no=""), dict(user_name="")):
            kw = dict(podetail_id=1, material_id=1, supplier_id=1, store_id=1, project_id=1, state_id=14, qty=1,
                      challan_no="A", challan_date=dt.date(2026, 12, 20), user_name="yss")
            kw.update(bad)
            with mock.patch.object(highrise_direct, "_run_out") as ro:
                with self.assertRaises(highrise_direct.HighRiseError):
                    HW.create_grn(**kw)
            ro.assert_not_called()

    def test_no_other_writes(self):
        with open(HW.__file__) as f:
            src = f.read()
        self.assertEqual(src.count("EXEC "), 1)
        for word in ("INSERT ", "UPDATE ", "DELETE ", "PurchaseBill", "RABill_Insert"):
            self.assertNotIn(word, src.split('"""', 2)[2])


if __name__ == "__main__":
    unittest.main()
