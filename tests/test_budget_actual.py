import io
import unittest
from unittest import mock

import features
import tasks
from features import budget_actual as B
from tests.fake import FakeDB, new_state, patch_all, scope

TITLES = [{"step_code": "P1A", "title": "CONSTRUCTION ACTUAL (EXPENDED) FOR PREVIOUS MONTH"},
          {"step_code": "P1D", "title": "SALARY ACTUAL (EXPENDED) FOR PREVIOUS MONTH"},
          {"step_code": "P3", "title": "PREPARE BUDGET VS ACTUAL FOR PREVIOUS MONTH AND UPTO PREVIOUS MONTH"},
          {"step_code": "P4", "title": "CHECK REPORT IS CORRECT?"}]

TASKS = [{"task_id": 101, "task_name": "BAS-Nov-26", "project": "ALL", "current_stage": "P3", "status": "Pending",
          "planned_end_time": "2026-12-05 18:30:00", "created_at": "2026-11-01 00:01:00", "doer": "Suman Kotal",
          "attachment_path": None},
         {"task_id": 102, "task_name": "BAS-Nov-26", "project": "A", "current_stage": "P2_JOIN",
          "status": "Completed", "planned_end_time": None, "created_at": "2026-11-01 00:01:00", "doer": None,
          "attachment_path": None},
         {"task_id": 103, "task_name": "BAS-Nov-26", "project": "D", "current_stage": "P1D", "status": "Pending",
          "planned_end_time": "2026-11-05 18:30:00", "created_at": "2026-11-01 00:01:00", "doer": "Rahul Das",
          "attachment_path": None},
         {"task_id": 90, "task_name": "BAS-Oct-26", "project": "ALL", "current_stage": "Completed",
          "status": "Completed", "planned_end_time": None, "created_at": "2026-10-01 00:01:00", "doer": None,
          "attachment_path": None}]

BVA_PATH = "fms_uploads/ba_sangam/20261020120000_BvA_Oct.xlsx"
EXP_PATH = "fms_uploads/ba_sangam/20261103100000_Expense_Nov.xlsx"
UPDATES = [{"task_id": 102, "from_stage": "P1A", "actual_time": "2026-11-03 10:00:00", "attachment_path": EXP_PATH},
           {"task_id": 90, "from_stage": "P3", "actual_time": "2026-10-20 12:00:00", "attachment_path": BVA_PATH},
           {"task_id": 90, "from_stage": "P4", "actual_time": "2026-10-21 12:00:00",
            "attachment_path": "fms_uploads/ba_sangam/photo.jpg"}]


def bva_book():
    """Budget vs actual, two-row merged header, Rs in lakhs, text numbers, subtotal and grand-total rows."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "BvA Oct-26"
    ws.append(["ALCOVE - NEW KOLKATA SANGAM"])
    ws.append(["Budget vs Actual upto 31-10-2026 (Rs in Lakhs)"])
    ws.append([])
    ws.append(["Budget Head", "Sub Head", "Budget", "Committed (WO / PO value)", "Actual", None, "Variance"])
    ws.append([None, None, "Approved", None, "For the month", "Upto date", None])
    ws.merge_cells("A4:A5")
    ws.merge_cells("B4:B5")
    ws.merge_cells("E4:F4")
    ws.append(["Civil", "Structure", "1,000", 800, 50, 950, 50])
    ws.append([None, "Finishing", 500, 100, 10, 200, 300])
    ws.append(["Civil Total", None, 1500, 900, 60, 1150, 350])
    ws.append(["MEP", "Electrical", "200", 210, 5, "230.00", "(30)"])
    ws.append(["Salary", None, 100, "-", 9, 40, 60])
    ws.append(["Grand Total", None, 1800, 1110, 74, 1420, 380])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def expense_book():
    """The ERP expense statement seen on S3 (Triveni Mall P1 files): actual only, one column per cost centre."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Expense"
    ws.append(["From 01-11-2026 To 30-11-2026"])
    ws.append(["COST CENTRE: Triveni CAM & Mall"])
    ws.append([])
    ws.append(["Particulars", "Parent Group", "Account Name", "Triveni - CAM", "Triveni - Mall"])
    ws.append(["Direct Expenses", "Direct Expenses", "Brokerage", None, 1000])
    ws.append(["Direct Expenses", None, "Total", None, 1000])
    ws.append(["Expenditure Accounts", "Interest Paid", "Interest (PL)", 1, None])
    ws.append(["Expenditure Accounts", "Legal Fees", "Stamp Duty", None, None])
    ws.append(["Expenditure Accounts", "Indirect Expenses", "Bank Charges", 10, None])
    ws.append(["Expenditure Accounts", "Indirect Expenses", "Printing", 20, 5])
    ws.append(["Expenditure Accounts", None, "Total", 30, 5])
    ws.append(["Expenditure Accounts", "Sales & Marketing Expenses", "Consultancy", 2, None])
    ws.append(["Income Accounts", "Rental Income", "Shop rent", None, 9999])
    ws.append([None, None, "GRAND Total", 30, 1005])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def fake_fetch(books):
    def fetch(portal, path):
        assert portal == "intrasite"
        if path not in books:
            raise RuntimeError("File not found on intrasite")
        return books[path], path.rsplit("/", 1)[-1], "application/vnd.ms-excel"
    return fetch


def routes(**over):
    r = {"alcovedb_2024.fms_step": TITLES,
         "FROM alcovedb_2024.fms_definition_access": [{"fms_id": 31, "emp_code": "AR000209"}],
         "FROM alcovedb_2024.fms_definition": [{"fms_id": 31, "fms_key": "ba_sangam"},
                                                {"fms_id": 32, "fms_key": "ba_curve"}],
         "FROM alcovedb_2024.fms_access": [{"emp_code": "AR000001"}],
         "task_updates u": UPDATES,
         "FROM fms_ba_sangam.tasks": TASKS}
    r.update(over)
    return r


FULL = dict(all_access=True)


class BudgetAccessTests(unittest.TestCase):
    def setUp(self):
        B._cache.clear()

    def test_listed_read_only(self):
        self.assertIn("budget_actual", [m.NAME for m in features.modules()])
        self.assertEqual(B.ACTIONS, {})

    def test_who(self):
        with patch_all(FakeDB(routes())):
            self.assertFalse(B.may_use(scope("AR000143")))
            self.assertTrue(B.may_use(scope("AR000143", **FULL)))
            self.assertTrue(B.may_use(scope("AR000367")))                     # All Access Admin
            self.assertTrue(B.may_use(scope("AR000001")))                     # engine admin
            self.assertTrue(B.can_view(scope("AR000209"), "ba_sangam"))       # Sangam FMS viewer
            self.assertFalse(B.can_view(scope("AR000209"), "ba_curve"))

    def test_outsider_refused(self):
        with patch_all(FakeDB(routes())):
            with self.assertRaises(tasks.ScopeError):
                features.run_tool(scope("AR000143"), "91", "budget_vs_actual", {"project": "sangam"}, new_state())
            with self.assertRaises(tasks.ScopeError) as e:
                B.budget_vs_actual(scope("AR000209"), "curve")
        self.assertIn("The Curve", str(e.exception))

    def test_viewer_of_one_project_sees_only_it(self):
        with patch_all(FakeDB(routes())), mock.patch("attachments.fetch", fake_fetch({})):
            out = B.budget_vs_actual(scope("AR000209"), "")
        self.assertEqual([p["project"] for p in out["projects"]], ["Sangam"])
        self.assertIn("The Curve", out["not_shown"])


class ParserTests(unittest.TestCase):
    def test_numbers(self):
        for raw, want in (("1,23,456.50", 123456.5), ("(1,200)", -1200), ("2.5 Cr", 2.5e7), ("5 L", 5e5),
                          ("Rs. 1,000", 1000), ("-", 0.0), (12, 12.0), ("abc", None), ("", None)):
            self.assertEqual(B._num(raw), want, raw)

    def test_budget_vs_actual_layout(self):
        p = B.parse_workbook(bva_book(), "BvA_Oct.xlsx")
        self.assertEqual((p["layout"], p["sheet"], p["header_row"]), ("budget_vs_actual", "BvA Oct-26", 5))
        self.assertEqual(p["unit_in_file"], "lakh")
        self.assertEqual(p["columns"]["actual"], "Actual Upto date")          # cumulative beats monthly
        heads = {h["head"]: h for h in p["heads"]}
        self.assertEqual(list(heads), ["Civil", "MEP", "Salary"])              # totals skipped
        civ = heads["Civil"]
        self.assertEqual((civ["budget"], civ["committed"], civ["actual"]), (1.5e8, 9e7, 1.15e8))
        self.assertEqual(civ["pct_used"], 76.7)
        self.assertNotIn("flags", civ)
        self.assertEqual(civ["sub_heads"][0]["flags"], [">= 90% used"])     # Structure 95 %
        self.assertEqual(heads["MEP"]["flags"], ["over budget", "committed over budget"])
        self.assertEqual(heads["MEP"]["remaining"], -3e6)
        self.assertEqual(heads["Salary"]["pct_used"], 40.0)
        self.assertEqual(heads["Salary"]["committed"], 0.0)
        self.assertEqual(p["grand_total"]["budget"], 1.8e8)

    def test_expense_statement_is_actual_only(self):
        p = B.parse_workbook(expense_book(), "Expense_Nov.xlsx")
        self.assertEqual(p["layout"], "actual_only")
        self.assertEqual((p["head_column"], p["sub_head_column"]), ("Parent Group", "Account Name"))
        heads = {h["head"]: h for h in p["heads"]}
        self.assertEqual(heads["Indirect Expenses"]["actual"], 35)
        self.assertEqual(heads["Direct Expenses"]["actual"], 1000)
        self.assertNotIn("pct_used", heads["Direct Expenses"])
        self.assertEqual(p["header_row"], 4)                 # not the blank 'Legal Fees' row under 'Interest Paid'
        self.assertNotIn("Rental Income", heads)
        self.assertEqual(heads["Sales & Marketing Expenses"]["actual"], 2)   # an expense, not income
        self.assertEqual(p["income_rows_left_out"], 1)

    def test_unrecognised(self):
        from openpyxl import Workbook
        wb = Workbook()
        wb.active.append(["Photo log"])
        wb.active.append(["taken", "by"])
        buf = io.BytesIO()
        wb.save(buf)
        self.assertIsNone(B.parse_workbook(buf.getvalue()))


class BudgetTests(unittest.TestCase):
    def setUp(self):
        B._cache.clear()

    def run_tool(self, books, name="budget_vs_actual", state=None, **args):
        db = FakeDB(routes())
        with patch_all(db), mock.patch("attachments.fetch", fake_fetch(books)) as _:
            out = B.run(scope("AR000143", **FULL), "91", name, {"project": "Sangam", **args}, state or new_state())
        return out, db

    def test_figures_from_p3_report(self):
        out, db = self.run_tool({BVA_PATH: bva_book(), EXP_PATH: expense_book()})
        self.assertIs(out["figures_available"], True)
        fig = out["projects"][0]["figures"]
        self.assertEqual(fig["layout"], "budget_vs_actual")
        src = fig["source"]
        self.assertEqual((src["file"], src["sheet"], src["month"], src["step"]),
                         ("20261020120000_BvA_Oct.xlsx", "BvA Oct-26", "BAS-Oct-26", "P3"))
        # the November P1A expense statement was tried first, then October's P3 won
        self.assertEqual([t["result"] for t in fig["files_tried"]], ["actual_only", "budget_vs_actual"])
        self.assertEqual({h["head"] for h in fig["flagged"]}, {"MEP"})
        self.assertNotIn("sub_heads", fig["heads"][0])
        self.assertFalse(any("REPLACE(" in q for q in db.queries))
        self.assertIn("% used = actual / budget", out["definitions"])
        nov = out["projects"][0]["months"][0]
        self.assertEqual((nov["month"], nov["overdue_steps"]), ("BAS-Nov-26", 2))

    def test_head_filter_and_sub_heads(self):
        out, _ = self.run_tool({BVA_PATH: bva_book()}, head="civil", level="sub_head")
        heads = out["projects"][0]["figures"]["heads"]
        self.assertEqual([h["head"] for h in heads], ["Civil"])
        self.assertEqual([s["sub_head"] for s in heads[0]["sub_heads"]], ["Structure", "Finishing"])

    def test_only_expense_statement(self):
        out, _ = self.run_tool({EXP_PATH: expense_book()})
        fig = out["projects"][0]["figures"]
        self.assertEqual(fig["figures_available"], "actual_only")
        self.assertIn("no budget column", fig["why"])
        self.assertFalse(out["figures_available"])
        self.assertIn("why", out)

    def test_no_readable_file(self):
        out, _ = self.run_tool({})
        fig = out["projects"][0]["figures"]
        self.assertFalse(fig["figures_available"])
        self.assertTrue(all("could not be read" in t["result"] for t in fig["files_tried"]))
        self.assertNotIn("photo.jpg", str(fig["files_tried"]))                # only spreadsheets tried

    def test_no_attachment_at_all(self):
        db = FakeDB(routes(**{"task_updates u": []}))
        with patch_all(db), mock.patch("attachments.fetch", fake_fetch({})):
            out = B.budget_vs_actual(scope("AR000143", **FULL), "sangam")
        self.assertIn("no spreadsheet", out["projects"][0]["figures"]["why"])

    def test_no_live_month(self):
        db = FakeDB(routes(**{"FROM fms_ba_sangam.tasks": []}))
        with patch_all(db), mock.patch("attachments.fetch", fake_fetch({})):
            out = B.budget_vs_actual(scope("AR000143", **FULL), "sangam")
        self.assertIn("no live Budget Actual month task", out["projects"][0]["figures"]["why"])

    def test_alerts_list_flagged_heads(self):
        out, _ = self.run_tool({BVA_PATH: bva_book()}, name="budget_alerts")
        self.assertEqual([(h["project"], h["head"]) for h in out["flagged_heads"]], [("Sangam", "MEP")])
        self.assertEqual(out["flagged_heads"][0]["month"], "BAS-Oct-26")
        self.assertEqual({a["alert"] for a in out["process_alerts"]}, {"Overdue step"})

    def test_parsed_files_cached(self):
        calls = []
        books = {BVA_PATH: bva_book()}

        def fetch(portal, path):
            calls.append(path)
            return fake_fetch(books)(portal, path)
        with patch_all(FakeDB(routes())), mock.patch("attachments.fetch", fetch):
            B.budget_vs_actual(scope("AR000143", **FULL), "sangam")
            B.budget_vs_actual(scope("AR000143", **FULL), "sangam")
        self.assertEqual(calls.count(BVA_PATH), 1)

    def test_pdf_and_excel(self):
        state = new_state()
        out, _ = self.run_tool({BVA_PATH: bva_book()}, state=state, format="pdf")
        self.assertTrue(state["files"][0][0].startswith(b"%PDF"))
        self.assertEqual(out["attachment"]["file"], state["files"][0][1])
        state = new_state()
        self.run_tool({BVA_PATH: bva_book()}, state=state, format="excel")
        self.assertTrue(state["files"][0][1].endswith(".xlsx"))

    def test_project_names(self):
        self.assertEqual(B._projects("Triveni Mall")[0][0], "ba_triveni_mall")
        self.assertEqual(B._projects("triveni")[0][0], "ba_triveni")
        self.assertEqual(B._projects("the curve")[0][0], "ba_curve")
        self.assertEqual(len(B._projects("")), 5)
        with self.assertRaises(tasks.ScopeError):
            B._projects("Calyx")

    def test_unreadable_schema_reported(self):
        def boom(sql):
            raise RuntimeError("You do not have access to 'fms_ba_sangam.tasks'.")
        with patch_all(FakeDB(routes(**{"FROM fms_ba_sangam.tasks": boom}))):
            out = B.budget_vs_actual(scope("AR000143", **FULL), "sangam")
        self.assertIn("not readable", out["projects"][0]["error"])


if __name__ == "__main__":
    unittest.main()
