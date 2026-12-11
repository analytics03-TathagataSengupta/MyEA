import io
import unittest
import zipfile
from unittest import mock

import openpyxl

import features.excel_export as x
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

ME = scope("AR000143", "Test Person")
COLS = ["Bill No", "Vendor", "Amount", "Age"]
ROWS = [["26-27/548", "zeta traders", "1200", "Old"], ["26-27/12", "Alpha Steel", 99.5, "New"],
        {"Bill No": "26-27/3", "Vendor": "beta cement", "Amount": None, "Age": "Old"},
        ["26-27/9", "", "15", "New"]]


def call(args, state=None):
    st = state if state is not None else new_state()
    with patch_all(FakeDB()):
        out = x.run(ME, "919999999999", "export_excel", args, st)
    return out, st


def sheets(st):
    wb = openpyxl.load_workbook(io.BytesIO(st["files"][-1][0]))
    return {ws.title: [[c.value for c in r] for r in ws.iter_rows(min_row=5, max_row=4 + ws.max_row)
                       if any(v is not None for v in (c.value for c in r)) and r[0].row < ws.max_row]
            for ws in wb}


class ExcelTest(unittest.TestCase):
    def test_alphabetical_case_insensitive_blanks_last(self):
        out, st = call({"title": "Old and new bills", "columns": COLS, "rows": ROWS, "sort_by": "Vendor"})
        self.assertTrue(out["ok"])
        data, fname, mime = st["files"][0]
        self.assertTrue(fname.startswith("Old_and_new_bills_") and fname.endswith(".xlsx"))
        self.assertEqual(mime, x.XLSX_MIME)
        rows = sheets(st)["Old and new bills"]
        self.assertEqual([r[1] for r in rows], ["Alpha Steel", "beta cement", "zeta traders", None])

    def test_numeric_sort_descending(self):
        _, st = call({"columns": COLS, "rows": ROWS, "sort_by": [{"column": "amount", "descending": True}]})
        rows = list(sheets(st).values())[0]
        self.assertEqual([r[2] for r in rows], ["1200", 99.5, "15", None])

    def test_group_sheets_old_new(self):
        out, st = call({"title": "Bills", "columns": COLS, "rows": ROWS, "group_by": "Age", "sort_by": "Vendor"})
        self.assertEqual([s["name"] for s in out["sheets"]], ["All", "New", "Old"])
        sh = sheets(st)
        self.assertEqual([r[1] for r in sh["Old"]], ["beta cement", "zeta traders"])
        out, _ = call({"columns": COLS, "rows": ROWS, "group_by": "Age", "summary_sheet": False})
        self.assertEqual([s["name"] for s in out["sheets"]], ["New", "Old"])

    def test_explicit_sheets(self):
        out, st = call({"title": "Bills", "sheets": [
            {"name": "Old bills", "columns": COLS, "rows": ROWS[:2]},
            {"name": "New bills", "columns": COLS, "rows": ROWS[2:]}], "sort_by": "Bill No"})
        self.assertEqual([s["rows"] for s in out["sheets"]], [2, 2])
        self.assertEqual(list(sheets(st)), ["Old bills", "New bills"])

    def test_last_table_from_insight(self):
        st = new_state()
        st["last_table"] = {"title": "Team scorecard", "columns": ["Name", "On time %"],
                            "rows": [["b", 50], ["A", 90]]}
        out, st = call({"use_last_table": True, "sort_by": "Name"}, st)
        self.assertEqual(list(sheets(st).values())[0], [["A", 90], ["b", 50]])
        with self.assertRaises(tasks.ScopeError):
            call({"use_last_table": True})

    def test_formula_text_stays_text(self):
        _, st = call({"columns": ["A"], "rows": [["=HYPERLINK(\"http://x\")"], ["ok\x07bell"]]})
        z = zipfile.ZipFile(io.BytesIO(st["files"][0][0]))
        xml = z.read("xl/worksheets/sheet1.xml").decode()
        self.assertNotIn("<f>", xml)
        self.assertIn("okbell", xml)

    def test_limits_and_errors(self):
        st = new_state()
        st["files"] = [(b"", "f", "x")] * 5
        with self.assertRaises(tasks.ScopeError):
            call({"columns": COLS, "rows": ROWS}, st)
        with self.assertRaises(tasks.ScopeError):
            call({"columns": COLS, "rows": ROWS, "sort_by": "Colour"})
        with self.assertRaises(tasks.ScopeError):
            call({"columns": COLS, "rows": []})
        with mock.patch.object(x, "available", lambda: False):
            out, st = call({"columns": COLS, "rows": ROWS})
        self.assertFalse(out["ok"])
        self.assertIn("openpyxl", out["error"])
        self.assertEqual(st["files"], [])


if __name__ == "__main__":
    unittest.main()
