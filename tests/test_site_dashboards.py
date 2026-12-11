import unittest

import features
import tasks
from features import site_dashboards as F
from tests.fake import FakeDB, new_state, patch_all, scope

SB = "AR002027"          # in SB_MENU_ALLOWED_EMP_CODES


class SiteDashboardTests(unittest.TestCase):
    def test_listed_and_access(self):
        self.assertIn("site_dashboards", [m.NAME for m in features.modules()])
        names = lambda s: {t["name"] for t in features.tools_for(s)}  # noqa: E731
        self.assertFalse({"parking_summary", "guarding_lookup"} & names(scope("AR000143")))
        self.assertIn("prepare_parking_reservation", names(scope(SB)))
        full = names(scope("AR002251", all_access=True))
        self.assertIn("parking_search", full)                       # bot full access may read
        self.assertNotIn("prepare_guarding_dates", full)            # but writes follow the portal list
        with self.assertRaises(tasks.ScopeError):
            features.run_tool(scope("AR000143"), "91", "parking_summary", {}, new_state())

    def test_summary_shape(self):
        db = FakeDB({"GROUP BY type": [{"type": "Regular", "total": 4, "allocated": "3"},
                                       {"type": "Exclusive", "total": 47, "allocated": "13"}],
                     "SUM(allocated) AS allocated FROM alcove_sales.parking_register WHERE project_id = 16 AND":
                     [{"total": 59, "allocated": "17"}],
                     "parking_reservation r": [{"n": 2}],
                     "v_parking_stock": [{"tower": 1, "level": "Gr. Floor", "all_spots_total": 59}]})
        with patch_all(db):
            out = F.run(scope(SB), "91", "parking_summary", {"kind": "four_wheeler", "tower": 1}, new_state())
        self.assertEqual((out["total"], out["allocated"], out["unallocated"]), (59, 17, 42))
        self.assertEqual(out["by_type"][0]["type"], "Exclusive")
        self.assertTrue(all("project_id = 16" in q or "v_parking_stock" in q for q in db.queries))

    def test_search_is_sanitised_and_has_no_mobile(self):
        db = FakeDB({"COUNT(*)": [{"n": 1}],
                     "FROM alcove_sales.two_wheeler_register": [{"parking_no": "Gr. B-1", "flat_id": "T15 1A",
                                                                "customer_name": "X", "tower": 15, "floor": "Ground",
                                                                "allocated": 1}]})
        with patch_all(db):
            out = F.run(scope(SB), "91", "parking_search", {"kind": "two_wheeler", "query": "Gr. B-1'; --"},
                        new_state())
        self.assertEqual(out["spots"][0]["allocated"], "Allocated")
        self.assertTrue(any("LIKE '%Gr. B-1 --%'" in q for q in db.queries))
        self.assertFalse(any("'Gr. B-1'" in q and ";" in q for q in db.queries))

    def test_guarding_lookup_never_selects_mobile_or_address(self):
        db = FakeDB({"COUNT(*)": [{"n": 1}], "guarding_charges_extra g": [{"flat_id": "T4 12B", "booking_no": 9}]})
        with patch_all(db):
            out = F.run(scope(SB), "91", "guarding_lookup", {"tower": 4}, new_state())
        q = [x for x in db.queries if "guarding_charges_extra" in x][0]
        self.assertNotIn("mobile", q)
        self.assertNotIn("address", q)
        self.assertIn("Construction ERP", out["note"])

    def test_pending_allocation(self):
        db = FakeDB({"FROM alcove_sales.parking_register WHERE": [{"flat_id": "T1 1A", "purchased": 2, "allocated": 1}],
                     "FROM alcove_sales.two_wheeler_register WHERE": [{"flat_id": "T1 1B", "purchased": 1,
                                                                       "allocated": 0}]})
        with patch_all(db):
            out = F.run(scope(SB), "91", "parking_pending_allocation", {}, new_state())
        self.assertEqual(out["four_wheeler"]["spots_pending"], 1)
        self.assertEqual(out["two_wheeler"]["flats"], 1)

    def test_reserve_flow(self):
        db = FakeDB({"FROM alcove_sales.parking_register p": [{"parking_no": "Gr. C-1", "allocated": 0, "flat_id": None,
                                                              "tower": 1, "type": "Exclusive", "purpose": None}],
                     "FROM `alcove_sales`.`parking_register`": [{"allocated": 0, "flat_id": None}]})
        with patch_all(db) as sent:
            F.run(scope(SB), "91", "prepare_parking_reservation", {"parking_no": "Gr. C-1", "action": "reserve"},
                  new_state())
            p = sent["store"]["pending.91"]
            self.assertEqual(p["actor"], SB)
            features.execute(p["action"], p["params"], p["actor"], "91")
        ins = [w for w in db.writes if "INSERT IGNORE INTO `alcove_sales`.`parking_reservation`" in w[0]][0]
        self.assertEqual(ins[1], (16, "Gr. C-1", F.PK_CAMPAIGN_PURPOSE, SB))
        import writes
        with patch_all(db), self.assertRaises(writes.WriteError):
            F._exec_reservation({"parking_no": "Gr. C-1", "action": "reserve"}, "AR000143", "91")

    def test_reserve_refuses_allocated_spot_in_tx(self):
        db = FakeDB({"FROM `alcove_sales`.`parking_register`": [{"allocated": 1, "flat_id": "T1 1A"}]})
        import writes
        with patch_all(db), self.assertRaises(writes.WriteError):
            F._exec_reservation({"parking_no": "Gr. C-1", "action": "reserve"}, SB, "91")
        self.assertFalse(any("INSERT" in w[0] for w in db.writes))
        db2 = FakeDB({"FROM alcove_sales.parking_register p": [{"parking_no": "Gr. C-1", "allocated": 1,
                                                               "flat_id": "T1 1A", "purpose": None}]})
        with patch_all(db2), self.assertRaises(tasks.ScopeError):
            F.run(scope(SB), "91", "prepare_parking_reservation", {"parking_no": "Gr. C-1", "action": "reserve"},
                  new_state())

    def test_guarding_dates_upsert(self):
        db = FakeDB({"FROM alcove_sales.sales_booking_master m": [{"booking_no": 9, "flat_id": "T4 12B",
                                                                  "completion_date": None}],
                     "FROM `alcove_sales`.`sales_booking_master`": [{"booking_no": 9}]})
        with patch_all(db) as sent:
            F.run(scope(SB), "91", "prepare_guarding_dates", {"flat": "T4 12B", "maintenance_start_date": "2026-03-01"},
                  new_state())
            p = sent["store"]["pending.91"]
            features.execute(p["action"], p["params"], p["actor"], "91")
            with self.assertRaises(tasks.ScopeError):
                F.run(scope(SB), "91", "prepare_guarding_dates", {"flat": "T4 12B", "completion_date": "1/3/26"},
                      new_state())
        up = [w for w in db.writes if "INSERT INTO `alcove_sales`.`guarding_charges_extra`" in w[0]][0]
        self.assertNotIn("address", up[0])
        self.assertEqual(up[1], [16, 9, "2026-03-01", SB])


if __name__ == "__main__":
    unittest.main()
