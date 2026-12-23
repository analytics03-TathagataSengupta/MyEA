import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import config  # noqa: E402
import spend  # noqa: E402
import store  # noqa: E402

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


class SpendTest(unittest.TestCase):
    def setUp(self):
        self.mem = {}
        self.p = [mock.patch.object(store, "get", lambda k, d=None: self.mem.get(k, d)),
                  mock.patch.object(store, "put", lambda k, v: self.mem.__setitem__(k, v)),
                  mock.patch.object(config, "MONTHLY_BUDGET_USD", 250.0)]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def test_cost_prices_cache_and_fast(self):
        u = {"input_tokens": 1000, "output_tokens": 1000, "cache_read_input_tokens": 40000,
             "cache_creation": {"ephemeral_1h_input_tokens": 40000, "ephemeral_5m_input_tokens": 0}}
        # 1000*4 + 1000*20 + 40000*0.2 + 40000*8 = 4000+20000+8000+320000 -> /1e6
        self.assertAlmostEqual(spend.cost(u, "claude-opus-5-5"), 0.352)
        self.assertAlmostEqual(spend.cost(dict(u, speed="fast"), "claude-opus-5-5"), 0.704)
        self.assertAlmostEqual(spend.cost({"cache_creation_input_tokens": 1000000}, "claude-opus-5-5"), 5.0)

    def _at(self, day, usd):
        self.mem[spend._key(dt.datetime(2026, 12, day, 12, tzinfo=IST))] = {"usd": usd, "calls": 1}
        return dt.datetime(2026, 12, day, 12, tzinfo=IST)

    def test_states_and_effort(self):
        now = self._at(16, 100.0)         # pace ~ 250 * (15.5/31 + 0.05) = 137.5
        with mock.patch.object(spend, "_now", lambda: now):
            self.assertEqual(spend.month()["state"], "ok")
            self.assertEqual(spend.effort("max", analytic=True), "max")
        now = self._at(16, 150.0)
        with mock.patch.object(spend, "_now", lambda: now):
            self.assertEqual(spend.state(), "tight")
            self.assertEqual(spend.effort("max", analytic=True), "medium")
            self.assertEqual(spend.effort("medium"), "low")
            self.assertFalse(spend.fast_allowed())
        now = self._at(20, 260.0)
        with mock.patch.object(spend, "_now", lambda: now):
            self.assertEqual(spend.state(), "over")
            self.assertEqual(spend.effort("high", analytic=True), "low")

    def test_record_adds_up(self):
        r = mock.Mock(usage={"input_tokens": 1000000, "output_tokens": 0}, model="claude-opus-5-5")
        spend.record(r); spend.record(r)
        m = spend.month()
        self.assertEqual((m["usd"], m["calls"]), (8.0, 2))


if __name__ == "__main__":
    unittest.main()
