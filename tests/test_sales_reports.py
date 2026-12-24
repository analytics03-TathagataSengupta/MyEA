import unittest
from datetime import date, datetime
from unittest import mock

import features
import tasks
from features import sales_reports as sr
from tests.fake import FakeDB, new_state, patch_all, scope

MENU = "AR002072"          # SB_MENU_ALLOWED
REPORTS_ONLY = "AR000045"  # SB_REPORTS_ONLY
VIEWER = "AR001275"        # SB_VIEW_ONLY
NOBODY = "AR000143"


def names(sc):
    with patch_all(FakeDB()):          # other modules' rules may read the DB
        return {t["name"] for t in features.tools_for(sc)}


class AccessTest(unittest.TestCase):
    def test_module_listed(self):
        self.assertIn("sales_reports", [m.NAME for m in features.modules()])

    def test_ordinary_employee_sees_nothing(self):
        n = names(scope(NOBODY))
        self.assertNotIn("sales_report", n)
        self.assertNotIn("sales_inventory", n)

    def test_full_access_bot_user_reads_reports(self):
        n = names(scope("AR002251", all_access=True))     # owner, 24-Dec-2026
        self.assertTrue({"sales_report", "sales_inventory"} <= n)

    def test_lists(self):
        self.assertTrue({"sales_report", "sales_inventory"} <= names(scope(MENU)))
        n = names(scope(REPORTS_ONLY))
        self.assertIn("sales_report", n)
        self.assertNotIn("sales_inventory", n)
        n = names(scope(VIEWER))
        self.assertIn("sales_inventory", n)
        self.assertNotIn("sales_report", n)

    def test_alias_code_counts(self):
        sc = scope(NOBODY)
        sc.me["aliases"] = [MENU]
        self.assertIn("sales_report", names(sc))

    def test_run_tool_rechecks(self):
        with patch_all(FakeDB()):
            with self.assertRaises(tasks.ScopeError):
                features.run_tool(scope(NOBODY), "91", "sales_report", {"report": "sales_percentage"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                sr.run(scope(NOBODY), "91", "sales_inventory", {}, new_state())

    def test_parking_pending_menu_only(self):
        db = FakeDB({"sales_booking_master m": []})
        with patch_all(db):
            with self.assertRaises(tasks.ScopeError):
                sr.run(scope(REPORTS_ONLY), "91", "sales_report", {"report": "parking_pending"}, new_state())
            out = sr.run(scope(MENU), "91", "sales_report", {"report": "parking_pending"}, new_state())
        self.assertEqual(out["summary"], {"four_wheeler_flats": 0, "two_wheeler_flats": 0})


class InventoryTest(unittest.TestCase):
    def test_counts_with_filters(self):
        db = FakeDB({"GROUP BY tower, type, status": [
            {"tower": "5", "type": "3 BHK", "status": "Unsold", "n": 4, "value": "30000000"}]})
        with patch_all(db):
            out = sr.run(scope(VIEWER), "91", "sales_inventory", {"tower": "T5", "bhk": "3BHK"}, new_state())
        self.assertEqual(out["total_units"], 4)
        self.assertEqual(out["by_tower_type_status"][0]["value"], "3,00,00,000")
        q = db.queries[0]
        self.assertIn("project_id = 16", q)
        self.assertIn("tower = '5'", q)
        self.assertIn("type = '3 BHK'", q)
        self.assertIn("status = 'Unsold'", q)
        self.assertNotIn("customer", q)

    def test_inventory_left(self):
        db = FakeDB()
        with patch_all(db):
            sr.run(scope(VIEWER), "91", "sales_inventory", {"status": "inventory_left"}, new_state())
        self.assertIn("status IN ('Unsold','Not Open for Sale')", db.queries[0])

    def test_bad_input_refused(self):
        with patch_all(FakeDB()):
            for a in ({"tower": "8"}, {"tower": "x'; DROP"}, {"bhk": "7"}, {"flat_id": "abc"},
                      {"status": "weird"}):
                with self.assertRaises(tasks.ScopeError):
                    sr.run(scope(VIEWER), "91", "sales_inventory", a, new_state())

    def test_one_flat(self):
        db = FakeDB({"FROM alcove_sales.raw_sheet": [{"flat_id": "T9 1F", "status": "Sold",
                                                      "total_consideration": 6752150, "customer": "X"}]})
        with patch_all(db):
            out = sr.run(scope(VIEWER), "91", "sales_inventory", {"flat_id": "t9/1f"}, new_state())
        self.assertIn("flat_id = 'T9 1F'", db.queries[0])
        self.assertEqual(out["flat"]["total_consideration"], "67,52,150")

    def test_file(self):
        db = FakeDB({"GROUP BY": [], "ORDER BY CAST(floor": [
            {"flat_id": "T5 8K", "tower": "5", "floor": "8", "type": "2 BHK", "status": "Unsold",
             "sba": 900, "view": "Garden", "total_consideration": 5000000}]})
        st = new_state()
        with patch_all(db):
            out = sr.run(scope(VIEWER), "91", "sales_inventory", {"tower": "5", "send_file": "csv"}, st)
        self.assertEqual(out["file"], st["files"][0][1])
        self.assertEqual(st["files"][0][2], "text/csv")
        self.assertIn("T5 8K", st["files"][0][0].decode("utf-8-sig"))


class ReportMathTest(unittest.TestCase):
    def test_collection_outstanding(self):
        db = FakeDB({"FROM alcove_sales.sales_booking_master": [
            {"bldg": "05", "total_sold": 10, "done_2080": 2, "done_4060": 0, "done_plain": 6,
             "notdone_2080": 0, "notdone_4060": 0, "notdone_plain": 2, "demand_raised": 1000,
             "outstanding": 300, "advance_done": -100, "advance_notdone": -50},
            {"bldg": "1", "total_sold": 4, "done_2080": 0, "done_4060": 0, "done_plain": 4,
             "notdone_2080": 0, "notdone_4060": 0, "notdone_plain": 0, "demand_raised": 500,
             "outstanding": 0, "advance_done": 0, "advance_notdone": 0}]})
        with patch_all(db):
            out = sr.run(scope(REPORTS_ONLY), "91", "sales_report", {"report": "collection_outstanding"},
                         new_state())
        s = out["summary"]
        self.assertEqual(s["total_sold"], 14)
        self.assertEqual(s["agreement_done"], 12)
        self.assertEqual(s["grand_outstanding"], "200")        # 300 + (-100)
        plot_a = out["sections"][0]["rows"]
        self.assertEqual(plot_a[0][0], 5)
        self.assertEqual(plot_a[0][8], "20%")                   # 2 of 10 not done
        self.assertIn("Unit Selected for 20:80 Scheme", db.queries[0])

    def test_sales_percentage(self):
        db = FakeDB({"FROM alcove_sales.raw_sheet": [
            {"tower": "4", "total_n": 100, "total_val": 100, "sold_n": 56, "sold_val": 51,
             "unsold_n": 44, "unsold_val": 49}]})
        with patch_all(db):
            out = sr.run(scope(MENU), "91", "sales_report", {"report": "sales_percentage"}, new_state())
        b_rows = out["sections"][1]["rows"]
        t4 = [r for r in b_rows if r[0] == 4][0]
        self.assertEqual(t4[5], "56%")                         # unit-count ratio, not value
        self.assertEqual(out["summary"]["sold_units"], 56)

    def test_agreement_pending_20pct(self):
        db = FakeDB({"FROM alcove_sales.sales_booking_master": [
            {"bldg": "1", "total_sold": 20, "notdone_plain": 10, "notdone_consideration": 67521500,
             "amount_pending": 0, "advance_received": 0}]})
        with patch_all(db):
            out = sr.run(scope(MENU), "91", "sales_report", {"report": "agreement_pending"}, new_state())
        self.assertEqual(out["summary"]["amount_not_done"], "1,35,04,300")

    def test_inr(self):
        self.assertEqual(sr.rpt_inr(123456789), "12,34,56,789")
        self.assertEqual(sr.rpt_inr(-1488407), "-14,88,407")
        self.assertEqual(sr.rpt_inr(999), "999")


def _sbm(no, bdate, flat, name, value=100, cancelled=None, mob=None, bldg="3"):
    return {"booking_no": no, "booking_date": bdate, "month_of_booking": mob, "cancelled_at": cancelled,
            "flat_id": flat, "customer_name": name, "superbuilt": 1, "builtup": 1, "carpet": 1,
            "total_considration": value, "booking_agency": "", "source_head": "", "sub_source": "",
            "bldg": bldg}


class RecordedSalesTest(unittest.TestCase):
    def test_transfer_counts_once_in_first_month(self):
        sbm = [_sbm(3037, date(2026, 9, 10), "T4 24C", "Mr. Sanjay Maji", cancelled=datetime(2026, 10, 20)),
               _sbm(3056, date(2026, 10, 15), "T3 26C", "SANJAY MAJI")]
        bc = [{"booking_no": 3037, "cancellation_date": date(2026, 10, 20), "cancellation_status": "Unit Transfer",
               "cancellation_type": "", "remarks_for_cancellation": "moved to T3 26C"}]
        out = sr.rpt_rec_build(sbm, bc)
        self.assertEqual(len(out.get("2026-09", [])), 1)
        self.assertNotIn("2026-10", out)
        self.assertEqual(out["2026-09"][0]["rec_note"], "Transferred to T3 26C")

    def test_cancel_before_close_drops_after_close_stays(self):
        sbm = [_sbm(1, date(2026, 9, 1), "T1 1A", "A", cancelled=datetime(2026, 9, 20)),
               _sbm(2, date(2026, 9, 2), "T1 1B", "B", cancelled=datetime(2026, 10, 5))]
        bc = [{"booking_no": 1, "cancellation_date": date(2026, 9, 20),
               "cancellation_status": "Cancellation Before Agreement"},
              {"booking_no": 2, "cancellation_date": date(2026, 10, 5),
               "cancellation_status": "Cancellation Before Agreement"}]
        out = sr.rpt_rec_build(sbm, bc)
        self.assertEqual([r["booking_no"] for r in out["2026-09"]], [2])
        self.assertTrue(out["2026-09"][0]["rec_note"].startswith("Cancelled"))

    def test_name_key_used_without_names(self):
        a = _sbm(10, date(2026, 9, 1), "T4 1A", None, cancelled=datetime(2026, 9, 25))
        b = _sbm(11, date(2026, 9, 20), "T5 2B", None)
        for r, k in ((a, "h1"), (b, "h1")):
            r.pop("customer_name")
            r["name_key"] = k
        bc = [{"booking_no": 10, "cancellation_date": date(2026, 9, 25), "cancellation_status": "Unit Transfer"}]
        out = sr.rpt_rec_build([a, b], bc)
        self.assertEqual(len(out["2026-09"]), 1)

    def test_paging_until_empty(self):
        pages = [[{"booking_no": i} for i in range(1, 501)], [{"booking_no": 501}], []]
        calls = []

        def fake(sql, limit=400):
            calls.append(sql)
            return pages[len(calls) - 1]
        with mock.patch.object(sr, "_q", fake):
            rows = sr._paged("booking_no", "sales_booking_master", "booking_no", "project_id = 16")
        self.assertEqual(len(rows), 501)
        self.assertIn("booking_no > 500", calls[1])
        self.assertEqual(len(calls), 3)

    def test_target_achievement(self):
        recorded = {"2026-11": [{"bldg": "5"}, {"bldg": "05"}, {"bldg": "9"}]}
        db = FakeDB({
            "FROM alcove_sales.booking_cancellation": [
                {"tower": "6", "cancellation_status": "Revived from Cancellation"},
                {"tower": "2", "cancellation_status": "Cancellation After Agreement"},
                {"tower": "2", "cancellation_status": "Unit Transfer"}],
            "year = 2026 AND month = 11": [{"lot": "LOT_A", "target": 20}, {"lot": "LOT_B", "target": 22}],
            "year = 2026 AND month = 12": [{"lot": "LOT_A", "target": 40}]})
        with patch_all(db), mock.patch.object(sr, "rpt_recorded_sales_by_month", lambda: recorded):
            st = new_state()
            out = sr.run(scope(MENU), "91", "sales_report",
                         {"report": "target_achievement", "year": 2026, "month": 11, "send_file": "pdf"}, st)
        s = out["summary"]
        self.assertEqual((s["target"], s["achieved"], s["revive"], s["cancel"]), (42, 3, 1, 1))
        self.assertEqual(s["next_month_target"], 40)
        rows = out["sections"][0]["rows"]
        self.assertEqual(rows[1][2], 2)        # lot A = towers 5, 05
        self.assertEqual(rows[2][2], 1)        # lot B = tower 9
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))

    def test_bad_month(self):
        with patch_all(FakeDB()):
            with self.assertRaises(tasks.ScopeError):
                sr.run(scope(MENU), "91", "sales_report", {"report": "booking_chart", "month": 13}, new_state())


class NoWritesTest(unittest.TestCase):
    def test_read_only(self):
        self.assertEqual(sr.ACTIONS, {})
        self.assertEqual(sr.JOBS, [])


if __name__ == "__main__":
    unittest.main()
