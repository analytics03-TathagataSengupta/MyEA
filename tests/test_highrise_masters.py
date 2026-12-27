import os
import re
import tempfile
import unittest
from unittest import mock

import highrise_direct
import highrise_writes_masters as W
import tasks
from features import highrise_indent as I
from features import highrise_masters as M
from features import highrise_workflow as HW


def _scope(code, name="X"):
    return tasks.Scope({"emp_code": code, "name": name, "aliases": []}, [code])


GSTIN = "19AAPFU0939F1ZS"          # checksum-valid test number


class FakeHighRise:
    """Answers the read queries of highrise_masters by what they ask for."""

    def __init__(self):
        self.similar = []
        self.suppliers = []
        self.by_gstin = []
        self.by_pan = []

    def __call__(self, sql, db="HighriseEngineering", limit=60):
        s = " ".join(sql.split())
        if "Library_File" in s:
            return [{"Lib_No": 64, "Lib_Name": "Standard Library Alcove"}, {"Lib_No": 65, "Lib_Name": "Alcove Library"}]
        if "FROM HighriseEngineering.dbo.Unit_LIB WHERE Unit_No" in s:
            return [{"Unit_No": 138, "U": "Kg"}] if "Unit_No = 138 AND Lib_no = 65" in s else []
        if "SELECT MCat_Id, MCat_Type" in s:
            out = [{"MCat_Id": 2823, "MCat_Type": 1, "N": "SS Pipe"}, {"MCat_Id": 2824, "MCat_Type": 3, "N": "73064000"}]
            return [r for r in out if f"{r['MCat_Id']}" in s.split("IN (")[1]]
        if "Lib_childpresent = 1" in s and "Material_No =" in s:
            return [{"Material_No": 61728, "N": "Consultant"}] if "61728" in s else []
        if "HighrisePurchase.dbo.Tax" in s:
            return [{"Tax_Scheme_Id": 5, "Name": "Input CGST 9% + SGST 9% RD", "Tax1": 9, "Tax2": 9}]
        if "Material_Lib M" in s:
            return list(self.similar)
        if "HighrisePurchase.dbo.Supplier S WHERE S.GUID" in s:
            return list(self.suppliers)
        if "Statewise_RegNos R JOIN HighrisePurchase.dbo.Supplier" in s:
            return list(self.by_gstin)
        if "itno" in s:
            return list(self.by_pan)
        if "Accounts.dbo.State WHERE State_Code" in s:
            return [{"State_ID": 14, "State": "West Bengal"}] if "'19'" in s else []
        if "MCat_Type = 1 AND GUID = 504 AND MCat_Id IN" in s:
            return [{"MCat_Id": 2823, "N": "SS Pipe"}]
        raise AssertionError("unexpected query: " + s[:200])


MAT = {"library_id": 65, "name": "SS Pipe - 8in - 304 Grade", "unit_id": 138, "category_id": 2823, "hsn_id": 2824,
       "group_id": 61728, "basic_rate": 300, "tax_scheme_id": 5}
SUP = {"name": "Zeta Test Traders", "address": "12 Park Street, Kolkata 700016", "gstin": GSTIN,
       "contact_person": "R Das", "mobile": "+91 98300 00000", "email": "x@zeta.in", "category_ids": [2823]}


class HighRiseMasters(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w") as f:
            f.write("highrise_user_id,highrise_user,emp_code,note\n57,yss,AR000979,t\n")
        self.hr = FakeHighRise()
        self.p = [mock.patch.object(HW, "LINKS_FILE", self.path),
                  mock.patch.object(highrise_direct, "configured", return_value=True),
                  mock.patch.object(highrise_direct, "rows", side_effect=AssertionError("no direct reads in tests")),
                  mock.patch.object(highrise_direct, "_run_out", side_effect=AssertionError("no writes in tests")),
                  mock.patch.object(M, "_q", side_effect=self.hr),
                  mock.patch.object(I, "has_page", return_value=True),
                  mock.patch.object(M, "_has_category", return_value=True),
                  mock.patch.object(M, "SUPPLIER_ADD", True)]
        for p in self.p:
            p.start()
        HW._LINKS["mtime"] = None

    def tearDown(self):
        for p in self.p:
            p.stop()
        os.unlink(self.path)

    def _run(self, tool, args, code="AR000979"):
        with mock.patch.object(M.features, "propose", side_effect=lambda ph, n, v, p, s, a: (v, p, s)):
            return M.run(_scope(code), "91", tool, args, {})

    # ── who ──
    def test_unlinked_refused_and_no_tools(self):
        with self.assertRaises(tasks.ScopeError):
            self._run("highrise_material_search", {"name": "pipe"}, code="AR001716")
        self.assertFalse(M.TOOLS[0]["who"](_scope("AR001716")))

    def test_page_right_required(self):
        with mock.patch.object(I, "has_page", return_value=False):
            for tool, args in (("highrise_prepare_material", MAT), ("highrise_prepare_supplier", SUP)):
                with self.assertRaises(tasks.ScopeError):
                    self._run(tool, args)

    def test_no_bank_or_pan_inputs(self):
        for t in M.TOOLS:
            props = " ".join(t["input_schema"].get("properties", {})).lower()
            self.assertNotRegex(props, r"bank|ifsc|account|pan\b|itno")

    # ── material ──
    def test_material_summary_tax_and_params(self):
        verb, params, summary = self._run("highrise_prepare_material", MAT)
        self.assertEqual(verb, "add_material")
        self.assertIn("ADD MATERIAL to Alcove Library", summary)
        self.assertIn("300.00 + GST 54.00", summary)
        self.assertIn("= 354.00", summary)
        self.assertEqual((params["uid"], params["code"], params["basic_rate"]), (57, "AR000979", "300.00"))

    def test_material_duplicates(self):
        self.hr.similar = [{"Material_No": 61729, "Lib_No": 65, "Material_Name": "SS Pipe 8in 304 Grade", "Unit": "Kg"}]
        with self.assertRaises(tasks.ScopeError):
            self._run("highrise_prepare_material", MAT)
        self.hr.similar = [{"Material_No": 9, "Lib_No": 64, "Material_Name": "SS PIPE - 8IN 304 GRADE", "Unit": "Kg"},
                           {"Material_No": 10, "Lib_No": 65, "Material_Name": "SS Pipe 6in 304 Grade", "Unit": "Kg"}]
        _, _, summary = self._run("highrise_prepare_material", MAT)
        self.assertIn("already in the other library (material id 9)", summary)
        self.assertIn("SS Pipe 6in 304 Grade (id 10", summary)

    def test_material_bad_inputs(self):
        for bad in ({"unit_id": 1}, {"category_id": 2824}, {"tax_scheme_id": 28}, {"basic_rate": 0},
                    {"library_id": 3}, {"group_id": 5}, {"name": "x" * 61}, {"name": "ab"}):
            with self.assertRaises(tasks.ScopeError, msg=str(bad)):
                self._run("highrise_prepare_material", {**MAT, **bad})
        with mock.patch.object(M, "_has_category", return_value=False):
            with self.assertRaises(tasks.ScopeError):
                self._run("highrise_prepare_material", MAT)

    def test_add_material_rechecks_and_calls_fixed_write(self):
        _, params, _ = self._run("highrise_prepare_material", MAT)
        with mock.patch.object(W, "add_material", return_value=(61730, "65.0146.0002.")) as am:
            out = M._add_material(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        self.assertIn("material 61730", out)
        a, kw = am.call_args
        self.assertEqual(a[:6], (65, "SS Pipe - 8in - 304 Grade", 138, 2823, 2824, 61728))
        self.assertEqual((str(a[6]), a[7], str(a[8]), a[10]), ("300.00", 5, "54.00", "yss"))
        self.assertEqual(kw["host"], "WhatsApp AR000979")
        # unlinked, right gone, or a duplicate appeared by YES time: nothing written
        with mock.patch.object(W, "add_material") as am:
            self.assertIn("not added", M._add_material(params, {"emp_code": "AR001716", "name": "Y"}, "91"))
            with mock.patch.object(I, "has_page", return_value=False):
                self.assertIn("not added", M._add_material(params, {"emp_code": "AR000979", "name": "Y"}, "91"))
            self.hr.similar = [{"Material_No": 1, "Lib_No": 65, "Material_Name": "SS Pipe 8in 304 Grade"}]
            self.assertIn("not added", M._add_material(params, {"emp_code": "AR000979", "name": "Y"}, "91"))
        am.assert_not_called()

    def test_supplier_add_off_by_default(self):
        with mock.patch.object(M, "SUPPLIER_ADD", False):
            tool = next(t for t in M.TOOLS if t["name"] == "highrise_prepare_supplier")
            self.assertFalse(tool["who"](tasks.Scope({"emp_code": "AR000979", "name": "T", "aliases": []},
                                                     ["AR000979"])))
            with mock.patch.object(W, "add_supplier") as add:
                out = M._add_supplier({"name": "X"}, {"emp_code": "AR000979", "name": "T"}, "91")
            add.assert_not_called()
            self.assertIn("switched off", out)

    # ── supplier ──
    def test_supplier_summary(self):
        verb, params, summary = self._run("highrise_prepare_supplier", SUP)
        self.assertEqual(verb, "add_supplier")
        self.assertIn("status Unapproved", summary)
        self.assertIn("(West Bengal)", summary)
        self.assertIn("Mobile: 9830000000", summary)
        self.assertNotRegex(summary.lower(), r"ifsc|account no")
        self.assertEqual(params["categories"], [2823])

    def test_supplier_refusals(self):
        for bad in ({"gstin": "19AAPFU0939F1ZY"}, {"mobile": "12345"}, {"email": "nope"}, {"address": "x"},
                    {"name": "y" * 61}):
            with self.assertRaises(tasks.ScopeError, msg=str(bad)):
                self._run("highrise_prepare_supplier", {**SUP, **bad})
        self.hr.suppliers = [{"SuppNo": 5, "SuppNm": "ZETA TEST TRADERS.", "Vendor_Status": 1}]
        with self.assertRaises(tasks.ScopeError):
            self._run("highrise_prepare_supplier", SUP)
        self.hr.suppliers = []
        self.hr.by_gstin = [{"SuppNo": 6, "SuppNm": "Other", "Vendor_Status": 1}]
        with self.assertRaises(tasks.ScopeError):
            self._run("highrise_prepare_supplier", SUP)
        self.hr.by_gstin = []
        self.hr.by_pan = [{"SuppNo": 7, "SuppNm": "Zeta Bihar", "Vendor_Status": 4}]
        with self.assertRaises(tasks.ScopeError):                   # PAN of a Black Listed supplier
            self._run("highrise_prepare_supplier", SUP)
        self.hr.by_pan = [{"SuppNo": 7, "SuppNm": "Zeta Bihar", "Vendor_Status": 1}]
        _, _, summary = self._run("highrise_prepare_supplier", SUP)
        self.assertIn("same PAN as existing supplier “Zeta Bihar”", summary)

    def test_add_supplier_calls_fixed_write(self):
        _, params, _ = self._run("highrise_prepare_supplier", SUP)
        with mock.patch.object(W, "add_supplier", return_value=2573) as ad:
            out = M._add_supplier(params, {"emp_code": "AR000979", "name": "Y"}, "91")
        self.assertIn("supplier 2573", out)
        a, kw = ad.call_args
        self.assertEqual(a, ("Zeta Test Traders", "12 Park Street, Kolkata 700016", "yss"))
        self.assertEqual((kw["state_id"], kw["gstin"], kw["categories"]), (14, GSTIN, [2823]))
        self.assertIn("[WhatsApp: X AR000979]", kw["remark"])
        self.hr.by_gstin = [{"SuppNo": 6, "SuppNm": "Other", "Vendor_Status": 1}]
        with mock.patch.object(W, "add_supplier") as ad:
            self.assertIn("not added", M._add_supplier(params, {"emp_code": "AR000979", "name": "Y"}, "91"))
        ad.assert_not_called()


class WritesMasters(unittest.TestCase):
    def test_gstin_checksum(self):
        self.assertTrue(W.gstin_ok("27AAPFU0939F1ZV"))
        self.assertTrue(W.gstin_ok(GSTIN.lower()))
        self.assertFalse(W.gstin_ok("27AAPFU0939F1ZX"))
        self.assertFalse(W.gstin_ok("27AAPFU0939F1Z"))

    def _placeholders(self, stmt):
        return len(re.findall(r"%[ds]", stmt))

    def test_fixed_statements_and_params(self):
        mp = W.material_params(65, "SS Pipe", 138, 2823, 2824, 61728, "300", 5, "54", "", "yss", "WhatsApp AR000979")
        self.assertEqual(self._placeholders(W._ADD_MATERIAL), len(mp))
        sp = W.supplier_params("Zeta", "12 Park Street", "yss", 14, GSTIN, categories=[2823], remark="[WhatsApp]")
        self.assertEqual(self._placeholders(W._ADD_SUPPLIER), len(sp))
        self.assertIn("AAPFU0939F", sp)                            # PAN from the GSTIN, never typed in
        self.assertIn("@Vender_Status = 0", W._ADD_SUPPLIER)        # always Unapproved
        for stmt in (W._ADD_MATERIAL, W._ADD_SUPPLIER):
            self.assertNotRegex(stmt.lower(), r"\b(insert|update|delete|merge|drop|alter|bank|ifsc)\b")
        with self.assertRaises(highrise_direct.HighRiseError):
            W.material_params(66, "SS Pipe", 138, 2823, 0, 0, "300", 5, "54", "", "yss")
        with self.assertRaises(highrise_direct.HighRiseError):
            W.supplier_params("Zeta", "12 Park Street", "yss", 14, "27AAPFU0939F1ZX")

    def test_writes_go_through_run_out(self):
        with mock.patch.object(highrise_direct, "_run_out", return_value={"Material_No": 61730, "TreeId": "65.1."}) as ro:
            self.assertEqual(W.add_material(65, "SS Pipe", 138, 2823, 0, 0, "300", 5, "54", "", "yss"), (61730, "65.1."))
        self.assertEqual(ro.call_args[0][:2], ("HighriseEngineering", W._ADD_MATERIAL))
        with mock.patch.object(highrise_direct, "_run_out", return_value={"SuppNo": 0}):
            with self.assertRaises(highrise_direct.HighRiseError):
                W.add_supplier("Zeta", "12 Park Street", "yss")


if __name__ == "__main__":
    unittest.main()
