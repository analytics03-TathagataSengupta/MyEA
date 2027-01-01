import json
import types
import unittest
from unittest import mock

import config
import tasks
from features import market_price as M
from tests.fake import FakeDB, new_state, patch_all, scope


def _blk(**kw):
    return types.SimpleNamespace(**kw)


def _resp(quotes, seen, stop="end_turn"):
    res = _blk(type="web_search_tool_result", content=[_blk(type="web_search_result", url=u) for u in seen])
    text = "Found these.\n```json\n" + json.dumps({"unit": "bag", "quotes": quotes, "notes": "OPC 53 bags"}) + "\n```"
    return _blk(stop_reason=stop, content=[res, _blk(type="text", text=text)])


def _q(seller, price, url, unit="Bag", **kw):
    return {"site": "IndiaMART", "seller": seller, "city": "Kolkata", "price_inr": price, "unit": unit,
            "gst": "excl", "min_order": "", "contact": kw.get("contact", ""), "url": url, "title": "", "note": ""}


class MarketPriceTest(unittest.TestCase):
    def setUp(self):
        M._cache.clear()
        # offline: no live HighRise (a test that needs it patches rows / configured itself)
        p = mock.patch("highrise_direct.configured", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_access_by_department_code_and_full(self):
        s = scope("AR000999")
        self.assertFalse(M.may_use(s))
        s.me["department"] = "Purchase"
        self.assertTrue(M.may_use(s))
        self.assertTrue(M.may_use(scope("AR000998", all_access=True)))
        with mock.patch.object(config, "MARKET_PRICE_CODES", {"AR000997"}):
            self.assertTrue(M.may_use(scope("AR000997")))

    def test_cheapest_average_five_sources_and_unverified_dropped(self):
        seen = [f"https://www.indiamart.com/p/{i}" for i in range(7)]
        quotes = [_q(f"Seller {i}", 380 + i * 10, seen[i], contact="98300 00000" if i == 0 else "") for i in range(7)]
        quotes.append(_q("Ghost Traders", 100, "https://www.indiamart.com/p/not-returned"))   # invented: dropped
        quotes.append(_q("Seller 1", 300, seen[1].replace("/1", "/1"), unit="kg"))            # other unit
        with mock.patch("assistant._call", return_value=_resp(quotes, seen)) as call, patch_all(FakeDB()):
            out = M.run(scope(all_access=True), "91", "market_price", {"material": "OPC 53 cement"}, new_state())
        web = out["market"]
        self.assertEqual(web["unit"], "bag")
        self.assertEqual(web["cheapest_inr"], 380)
        self.assertEqual(web["average_inr"], 410)
        self.assertEqual(len(web["sources"]), 5)
        self.assertEqual(web["sources"][0]["contact"], "98300 00000")
        self.assertEqual(web["dropped_unverified"], 1)
        self.assertEqual(web["other_unit_quotes"], 1)
        self.assertNotIn("alcove_highrise", out)                  # PO history only when asked
        self.assertIn("highrise_last_approved", out)
        tools = call.call_args.kwargs["tools"]
        self.assertNotIn("allowed_domains", tools[0])             # whole internet by default
        self.assertEqual(web["sites"], "whole internet")

    def test_cached_second_time(self):
        seen = ["https://tradeindia.com/a"]
        with mock.patch("assistant._call", return_value=_resp([_q("A", 50, seen[0])], seen)) as call, \
                patch_all(FakeDB()):
            M.run(scope(all_access=True), "91", "market_price", {"material": "binding wire"}, new_state())
            out = M.run(scope(all_access=True), "91", "market_price", {"material": "binding wire"}, new_state())
        self.assertEqual(call.call_count, 1)
        self.assertIn("cached_minutes_ago", out["market"])
        self.assertIn("fewer_sources", out["market"])

    def test_nothing_verifiable(self):
        with mock.patch("assistant._call", return_value=_resp([_q("X", 10, "https://x.com/1")], [])), \
                patch_all(FakeDB()):
            out = M.run(scope(all_access=True), "91", "market_price", {"material": "rare thing"}, new_state())
        self.assertEqual(out["market"]["quotes_found"], 0)

    def test_refusal_and_short_name(self):
        with self.assertRaises(tasks.ScopeError):
            M.run(scope(all_access=True), "91", "market_price", {"material": "x"}, new_state())
        with mock.patch("assistant._call", return_value=_blk(stop_reason="refusal", content=[])), \
                patch_all(FakeDB()), self.assertRaises(tasks.ScopeError):
            M.run(scope(all_access=True), "91", "market_price", {"material": "cement"}, new_state())

    def test_unit_normalising(self):
        for raw, want in (("bag (50 kg)", "bag"), ("Per Bag", "bag"), ("Kgs", "kg"), ("/ MT", "mt"),
                          ("1 Piece", "nos"), ("Square Feet", "sqft")):
            self.assertEqual(M._unit(raw), want, raw)
        self.assertEqual(M._clean_row({"approved_rate_date": "2025-12-05 14:51:44.687000"})["approved_rate_date"],
                         "05-Dec-2025")

    def test_domains_limit_when_set(self):
        with mock.patch.dict("os.environ", {"MARKET_PRICE_DOMAINS": "indiamart.com, moglix.com"}):
            t = M._tools()
        self.assertEqual(t[0]["allowed_domains"], ["indiamart.com", "moglix.com"])

    def test_erp_when_asked(self):
        row = {"po_date": None, "po_no": "PO/1", "material": "CEMENT OPC 53", "unit": "Bag", "rate_inr": 365,
               "qty": 200, "supplier": "ABC", "project": "Duets"}
        with mock.patch("highrise_direct.configured", return_value=True), \
                mock.patch("highrise_direct.rows", return_value=[row]) as rows:
            out = M.erp_last_rates("OPC 53 cement")
        self.assertEqual(out["last_purchases"][0]["rate_inr"], 365.0)
        self.assertIn("Material_Name LIKE '%OPC%'", rows.call_args.args[0])


    def test_last_approved_price(self):
        row = {"approved_rate_date": None, "highrise_material": "Cement OPC 53 Grade", "unit": "Bag",
               "rate_inr": 372, "discount": 0, "supplier": "ABC", "approved_by": "X", "project": "Duets"}
        calls = []

        def rows(sql, db, limit=0):
            calls.append(sql)
            return [row] if "'%53%'" not in sql else []          # full set misses, shorter set hits
        with mock.patch("highrise_direct.configured", return_value=True), mock.patch("highrise_direct.rows", rows):
            out = M.last_approved("OPC 53 grade cement")
        self.assertEqual(out["last_approved"]["rate_inr"], 372.0)
        self.assertNotIn("discount", out["last_approved"])
        self.assertNotIn("grade", " ".join(calls).lower().split("like")[1])   # generic word not matched
        with mock.patch("highrise_direct.configured", return_value=True), \
                mock.patch("highrise_direct.rows", return_value=[]):
            self.assertIn("No approved price", M.last_approved("unobtainium rod")["note"])


if __name__ == "__main__":
    unittest.main()
