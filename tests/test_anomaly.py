import os
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import config
import features
import features.anomaly as m
from features import insights, pc_desk
from tests.fake import FakeDB, new_state, patch_all, scope

NOW = datetime(2026, 12, 11, 11, 0)
FULL = scope("AR002251", "Owner", all_access=True)
PLAIN = scope("AR000143", "Ritu Das")


def rows(db, stage, n, days_over=1.0, doer="AR000500"):
    dl = NOW - timedelta(days=days_over)
    return [{"source_db": db, "task_id": str(i), "current_stage": stage, "planned_end_time": dl.isoformat(sep=" "),
             "first_planned": None, "doer_code": doer} for i in range(n)]


def seed_history(store_dict, days=10, snap=None):
    for i in range(1, days + 1):
        store_dict[m.SNAP + (NOW.date() - timedelta(days=i)).isoformat()] = dict(
            snap or {"fms_purchase|P3": [3, 1.0], "fms_wo|P2": [6, 2.0]})


def env(**kw):
    base = {"ANOMALY_ALERTS": "", "ANOMALY_MAX": ""}
    base.update(kw)
    return mock.patch.dict(os.environ, base)


class CompareTest(unittest.TestCase):
    def test_rules(self):
        base = {"a|P1": [3, 1.0], "b|P1": [6, 2.0], "c|P1": [0.2, 0.1], "d|P1": [2, 0.2]}
        today = {"a|P1": [6, 1.0],      # 2x count, >= 5 -> flag
                 "b|P1": [11, 2.0],     # 1.8x -> no
                 "c|P1": [5, 0.0],      # new step: floor 1 -> 5x -> flag
                 "d|P1": [4, 9.0],      # < 5 tasks -> no, whatever the wait
                 "e|P1": [5, 3.0]}      # unseen: flag
        got = {f["db"]: f["why"] for f in m.compare(today, base, 10)}
        self.assertEqual(set(got), {"a", "c", "e"})
        wait = m.compare({"b|P1": [7, 4.5]}, base, 10)
        self.assertEqual(wait[0]["why"], ["wait"])
        self.assertEqual(m.compare({"b|P1": [7, 4.5]}, {"b|P1": [6, 0.3]}, 10), [])   # tiny wait baseline ignored
        self.assertEqual(m.compare(today, base, m.MIN_DAYS - 1), [])                   # too little history

    def test_baseline_counts_missing_days_as_zero(self):
        with patch_all(FakeDB()) as sent:
            day = NOW.date()
            sent["store"][m.SNAP + (day - timedelta(days=1)).isoformat()] = {"x|P1": [10, 2.0]}
            sent["store"][m.SNAP + (day - timedelta(days=2)).isoformat()] = {"y|P1": [4, 0.0]}
            sent["store"][m.SNAP + (day - timedelta(days=40)).isoformat()] = {"x|P1": [99, 9.0]}   # too old
            base, days = m.baseline(day)
        self.assertEqual(days, 2)
        self.assertEqual(base["x|P1"], [5.0, 1.0])
        self.assertEqual(base["y|P1"], [2.0, 0.0])

    def test_current_reuses_pc_desk_fetcher(self):
        r = rows("fms_purchase", "p3", 4, 2.0) + rows("fms_purchase", "P3", 2, -1.0) \
            + rows("fms_wo", "P2", 3, doer="AR000900") \
            + [dict(rows("fms_wo", "P2", 1)[0], planned_end_time="2026-03-01 10:00:00")]   # before PC_MIN_DEADLINE
        with mock.patch.object(pc_desk, "_fetch_fms", lambda: (r, ["FMS group (2 schemas): x"])), \
                mock.patch.object(pc_desk, "_inactive", lambda: {"AR000900"}):
            snap, failed = m.current(NOW)
        self.assertEqual(snap, {"fms_purchase|P3": [6, 1.3]})     # (4*2 + 2*0) / 6, inactive + old dropped
        self.assertEqual(len(failed), 1)


class JobTest(unittest.TestCase):
    def _patches(self, fetched):
        return [mock.patch.object(pc_desk, "_fetch_fms", lambda: (fetched, [])),
                mock.patch.object(pc_desk, "_inactive", lambda: set()),
                mock.patch.object(insights, "fms_defs", lambda: [
                    {"fms_key": "purchase", "task_db": "fms_purchase", "title": "Purchase FMS"}]),
                mock.patch.object(insights, "fms_steps", lambda: {
                    ("fms_purchase", "P3"): {"title": "PO release"}})]

    def test_off_by_default_records_snapshot_only(self):
        fetched = rows("fms_purchase", "P3", 9)
        ps = self._patches(fetched)
        with env(), patch_all(FakeDB()) as sent:
            for p in ps:
                p.start()
            try:
                seed_history(sent["store"])
                self.assertEqual(m.watch_run(NOW), 0)
            finally:
                for p in ps:
                    p.stop()
        self.assertEqual(sent["wa"], [])
        self.assertEqual(sent["store"][m.SNAP + "2026-12-11"], {"fms_purchase|P3": [9, 1.0]})
        self.assertTrue(m.watch_when(NOW))
        self.assertFalse(m.watch_when(NOW.replace(hour=10, minute=59)))
        self.assertIn("anomaly_watch", [j.name for j in features.jobs()])

    def test_alerts_owner_digest_and_fms_superuser_once(self):
        fetched = rows("fms_purchase", "P3", 9) + rows("fms_legacy_x", "P1", 12) + rows("fms_wo", "P2", 6)
        db = FakeDB({"fms_definition_access": [
            {"task_db": "fms_purchase", "code": "AR000326", "role": "superuser"},
            {"task_db": "fms_purchase", "code": "AR000400", "role": "viewer"}]})
        ps = self._patches(fetched)
        with env(ANOMALY_ALERTS="1"), patch_all(db) as sent, \
                mock.patch.object(config, "OWNER_CODES", {"AR002251"}), \
                mock.patch.object(config, "ADMIN_PHONES", set()):
            for p in ps:
                p.start()
            try:
                seed_history(sent["store"])
                n = m.watch_run(NOW)
                again = m.watch_run(NOW)
            finally:
                for p in ps:
                    p.stop()
        self.assertEqual((n, again), (2, 0))                     # owner + Purchase superuser; once a day
        texts = [t for _, t in sent["wa"]]
        self.assertIn("Purchase FMS", texts[0])
        self.assertIn("fms_legacy_x", texts[0])                   # legacy FMS: owners' digest only
        self.assertNotIn("fms_wo", texts[0])                      # 6 vs normal 6: not flagged
        self.assertIn("P3 PO release", texts[1])
        self.assertNotIn("fms_legacy_x", texts[1])
        self.assertEqual(sorted(sent["store"][m.SENT + "2026-12-11"]), ["AR000326", "AR002251"])
        q = [x for x in db.queries if "fms_definition_access" in x][0]
        self.assertIn("'superuser', 'viewer'", q)
        self.assertNotIn("fms_legacy_x", q)

    def test_cap(self):
        fetched = rows("fms_purchase", "P3", 9)
        db = FakeDB({"fms_definition_access": [{"task_db": "fms_purchase", "code": "AR000326", "role": "superuser"}]})
        ps = self._patches(fetched)
        with env(ANOMALY_ALERTS="1", ANOMALY_MAX="1"), patch_all(db) as sent, \
                mock.patch.object(config, "OWNER_CODES", {"AR002251"}), \
                mock.patch.object(config, "ADMIN_PHONES", set()):
            for p in ps:
                p.start()
            try:
                seed_history(sent["store"])
                m.watch_run(NOW)
            finally:
                for p in ps:
                    p.stop()
        self.assertEqual(len(sent["wa"]), 1)

    def test_owners_superuser_else_viewers(self):
        db = FakeDB({"fms_definition_access": [
            {"task_db": "a_db", "code": "AR000001", "role": "superuser"},
            {"task_db": "a_db", "code": "AR000002", "role": "viewer"},
            {"task_db": "b_db", "code": "AR000003", "role": "viewer"},
            {"task_db": "b_db", "code": "AR000004", "role": "viewer"},
            {"task_db": "b_db", "code": "AR000005", "role": "viewer"},
            {"task_db": "b_db", "code": "AR000006", "role": "viewer"},
            {"task_db": "b_db", "code": "AR000007", "role": "viewer"}]})
        with patch_all(db), mock.patch.object(pc_desk, "_inactive", lambda: {"AR000003"}):
            got = m.fms_owners(["a_db", "b_db", "bad name;"])
        self.assertEqual(got, {"a_db": ["AR000001"], "b_db": ["AR000004", "AR000005", "AR000006"]})


class ToolTest(unittest.TestCase):
    def test_full_only(self):
        with patch_all(FakeDB()):
            self.assertIn("anomaly_today", [t["name"] for t in features.tools_for(FULL)])
            self.assertNotIn("anomaly_today", [t["name"] for t in features.tools_for(PLAIN)])
            with self.assertRaises(Exception):
                features.run_tool(PLAIN, "9100", "anomaly_today", {}, new_state())

    def test_today(self):
        fetched = rows("fms_purchase", "P3", 9)
        with patch_all(FakeDB()) as sent, \
                mock.patch.object(pc_desk, "_fetch_fms", lambda: (fetched, [])), \
                mock.patch.object(pc_desk, "_inactive", lambda: set()), \
                mock.patch.object(insights, "fms_defs", lambda: []), \
                mock.patch.object(insights, "fms_steps", lambda: {}), \
                mock.patch("tasks.now", lambda: NOW):
            out = m.run(FULL, "9100", "anomaly_today", {}, new_state())
            self.assertEqual(out["flags"], [])
            self.assertIn("note", out)
            seed_history(sent["store"])
            out = m.run(FULL, "9100", "anomaly_today", {}, new_state())
            self.assertEqual(out["flags"][0]["pending"], 9)
            self.assertNotIn(m.SNAP + "2026-12-11", sent["store"])          # the tool never records


if __name__ == "__main__":
    unittest.main()
