import unittest

import features
from features import quote
from tests.fake import FakeDB, new_state, patch_all, scope

SALES = "AR000471"          # in SB_MENU_ALLOWED_EMP_CODES (APP.py:48332)
OTHER = "AR000143"

SLABS = [
    {"seq": 1, "slab_pct": "50000/100000", "construction_pct": None, "label_1bhk": "Token", "label_23bhk": "Token"},
    {"seq": 2, "slab_pct": "10%", "construction_pct": None, "label_1bhk": "Booking", "label_23bhk": "Booking"},
    {"seq": 3, "slab_pct": "10%", "construction_pct": None, "label_1bhk": "Agreement", "label_23bhk": "Agreement"},
    {"seq": 4, "slab_pct": "50%", "construction_pct": "50%", "label_1bhk": "Half", "label_23bhk": "Half"},
    {"seq": 5, "slab_pct": "30%", "construction_pct": "90%", "label_1bhk": "End", "label_23bhk": "End"},
]
FLAT = {"flat_id": "T4 24B", "flat": "B", "floor": "24", "status": "Unsold", "type": "3 BHK", "sba": "1400.00",
        "base_price": "7700000.00", "plc": "100000.00", "fec": "50000.00", "garden_price": "0.00",
        "garden_area": "0.00", "token": "350000.00", "scheme": None, "view": None,
        "construction_status": "Roof", "construction_percent": "0.40", "construction_percent3": "0.60",
        "tower": "4", "derived_status": "Unsold"}


def db(held=()):
    return FakeDB({
        "v_flat_current_status": [FLAT],
        "select flat_id, flat, floor, status from alcove_sales.raw_sheet": [
            {"flat_id": "T4 24B", "flat": "B", "floor": "24", "status": "Unsold"},
            {"flat_id": "T4 2A", "flat": "A", "floor": "2", "status": "Sold"},
            {"flat_id": "T4 3A", "flat": "A", "floor": "3", "status": "Unsold"}],
        "from alcove_sales.unit_hold": [{"flat_id": f} for f in held],
        "v_parking_stock": [{"level": "Gr. Floor", "regular_total": "7", "dependent_total": "7"},
                            {"level": "1st/2nd Level", "regular_total": "19", "dependent_total": "23"}],
        "parking_register": [{"type": "Exclusive", "n": 10}],
        "v_two_wheeler_stock": [{"n": "5"}],
        "from alcove_sales.parking_stock": [],
        "sales_booking_master": [{"ground_level_independent": 7, "level_1st_2nd_independent": 19}],
        "parking_price": [{"tower": "4", "exclusive": "550000", "dependent": "400000",
                           "independent": "475000", "two_wheeler": "70000"}],
        "price_slab": SLABS,
        "select status from alcove_sales.raw_sheet": [{"status": "Unsold"}],
    })


class QuoteTests(unittest.TestCase):
    def test_module_listed(self):
        self.assertIn("quote", [m.NAME for m in features.modules()])

    def test_access(self):
        names = lambda s: {t["name"] for t in features.tools_for(s)}
        self.assertFalse({"quote_units", "quote_cost_sheet", "prepare_quote_log"} & names(scope(OTHER)))
        # full access reads (owner, 24-Dec-2026); logging a quote stays with the portal's list
        n = names(scope("AR002219", all_access=True))
        self.assertIn("quote_cost_sheet", n)
        self.assertNotIn("prepare_quote_log", n)
        self.assertTrue({"quote_units", "quote_cost_sheet", "prepare_quote_log"} <= names(scope(SALES)))
        with patch_all(db()):
            with self.assertRaises(quote.tasks.ScopeError):
                features.run_tool(scope(OTHER), "91", "quote_cost_sheet", {"tower": "4", "unit": "24B"}, new_state())

    def test_pricing_matches_portal_logic(self):
        st = new_state()
        with patch_all(db()):
            out = quote.run(scope(SALES), "91", "quote_cost_sheet",
                            {"tower": "T4", "unit": "24b", "independent": 1, "two_wheeler": 9}, st)
        apt = 7700000 + 100000 + 50000
        park = 475000 + 3 * 70000            # two-wheeler clamped to 3 (csp_collect_nos)
        total = apt + park
        self.assertEqual(out["total_consideration"], total)
        self.assertEqual(out["initial_token"], 350000)
        self.assertEqual(out["booking_amount"], round(total * 0.10 - 350000, 2))
        # 60% built: seq 2, 3, 4 achieved (10 + 10 + 50 = 70%), seq 5 (needs 90%) not
        self.assertAlmostEqual(out["total_demand_as_on_date"], round(total * 0.70, 2), places=2)
        self.assertEqual(out["agreement_payment"],
                         round(total * 0.70 - 350000 - out["booking_amount"], 2))
        indep = next(p for p in out["parking"] if p["type"] == "Independent Parking")
        self.assertFalse(indep["tower_stock_available"])         # 7+19 stock, 7+19 allocated
        self.assertEqual(len(st["files"]), 1)
        data, fname, mime = st["files"][0]
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertEqual((fname, mime), ("Cost_Sheet_T4_24B.pdf", "application/pdf"))

    def test_words(self):
        self.assertEqual(quote.cs_words_inr(800000), "Rupees Eight Lakh Only")
        self.assertEqual(quote.cs_words_inr(12345678.5),
                         "Rupees One Crore Twenty Three Lakh Forty Five Thousand Six Hundred Seventy "
                         "Eight and Fifty Paise Only")

    def test_units_filter_like_public_form(self):
        with patch_all(db(held=["T4 3A"])):
            out = quote.run(scope(SALES), "91", "quote_units", {"tower": "4"}, new_state())
        self.assertEqual(out["quotable_units"], ["24B"])

    def test_bad_input_refused(self):
        with patch_all(db()) as _:
            for args in ({"tower": "8", "unit": "1A"}, {"tower": "4", "unit": "1A'; DROP"}):
                with self.assertRaises(quote.tasks.ScopeError):
                    quote.run(scope(SALES), "91", "quote_cost_sheet", args, new_state())
            with self.assertRaises(quote.tasks.ScopeError):
                quote.run(scope(SALES), "91", "prepare_quote_log",
                          {"sf_lead_id": "123", "mobile": "9830000000", "tower": "4", "unit": "24B"}, new_state())
            with self.assertRaises(quote.tasks.ScopeError):     # sold unit is not offered
                quote.run(scope(SALES), "91", "prepare_quote_log",
                          {"sf_lead_id": "L-02/11/2026-450783", "mobile": "9830000000",
                           "tower": "4", "unit": "2A"}, new_state())

    def test_propose_then_insert(self):
        import actions
        d = db()
        st = new_state()
        with patch_all(d) as sent:
            r = quote.run(scope(SALES), "919999999999", "prepare_quote_log",
                          {"sf_lead_id": "l-02 /11/ 2026 - 450783", "mobile": "098300 00000",
                           "tower": "4", "unit": "24B", "exclusive": 1}, st)
            self.assertEqual(r["status"], "awaiting_confirmation")
            self.assertEqual(d.writes, [])
            self.assertEqual(len(st["files"]), 1)
            msg = actions.execute("919999999999")
            self.assertNotIn("Not saved", msg)
            self.assertEqual(sent["wa"], [])                     # nobody messaged
        ins = [w for w in d.writes if w[0].startswith("INSERT")]
        self.assertEqual(len(ins), 1)
        sql, vals = ins[0]
        self.assertIn("INSERT INTO alcove_sales.cost_sheet_request", sql)
        self.assertIn("'pending'", sql)
        self.assertEqual(vals[1], "919830000000")
        self.assertEqual(vals[5], "T4 24B")
        self.assertEqual(vals[-1], "L-02 / 11 / 2026-450783")
        self.assertEqual(vals[8], 1)                             # nos_exclusive
        self.assertTrue(any(w[0].startswith("UPDATE alcove_sales.cost_sheet_request") for w in d.writes))

    def test_action_rechecks_permission_and_state(self):
        params = {"sf_lead_id": "L-02 / 11 / 2026-1", "mobile": "919830000000", "flat_id": "T4 24B",
                  "nos": {"independent": 0, "dependent": 0, "exclusive": 0, "two_wheeler": 0},
                  "category": "SUTEI", "tower": "4", "unit": "24B", "total": 1.0, "codes": [OTHER]}
        d = db()
        with patch_all(d):
            self.assertIn("Not saved", self._exec(params, OTHER))
        self.assertFalse([w for w in d.writes if w[0].startswith("INSERT")])
        d = db(held=["T4 24B"])
        with patch_all(d):
            self.assertIn("Not saved", self._exec(dict(params, codes=[SALES]), SALES))
        self.assertFalse([w for w in d.writes if w[0].startswith("INSERT")])

    def _exec(self, params, actor):
        import actions
        actions.propose("91", "feat:quote:log", params, "x", actor)
        return actions.execute("91")


if __name__ == "__main__":
    unittest.main()
