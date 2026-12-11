import unittest
from datetime import date, datetime
from unittest import mock

import features
import tasks
import writes
from features import quality
from tests.fake import FakeDB, new_state, patch_all, scope

NOW = datetime(2026, 12, 11, 10, 0)     # Friday of QC Week 37
CFG = {"Support Ticket": {"db": "alcovedb_2024", "support_ticket": True},
       "FMS - X": {"db": "fms_x", "self_join": [{"stages": ["P3"], "maker_col": "submit_emp_id",
                                                 "backward_only": True, "step_label": "P3 – wrong (P2 doer)"}]},
       "FMS - Y": {"db": "fms_y", "reject_queries": [{"table": "task_updates", "where": "decision='No'",
                                                      "blame_col": "actual_emp_id", "date_col": "actual_time",
                                                      "step_label": "Y return"}]}}


def db():
    return FakeDB({
        "NOT EXISTS": [{"ec": "AR000143", "tid": 5, "at": "2026-12-08 10:00:00"}],
        "Re-Open": [{"ec": "AR000143", "tid": 6, "at": "2026-12-09 10:00:00"}],
        "FROM fms_x.task_updates u": [{"ec": "AR000143", "tid": 1, "fs": "P3", "dcn": "No", "at": "2026-12-08 11:00:00"},
                                      {"ec": "AR000200", "tid": 2, "fs": "P3", "dcn": "Yes", "at": "2026-12-08 11:00:00"}],
        "FROM fms_y.task_updates t": [{"task_id": 9, "decision": "Yes", "actual_time": "2026-12-09 09:00:00",
                                       "actual_emp_id": "AR000143"}],
        "STATUS <> 'INACTIVE'": [{"c": "AR000143"}, {"c": "AR000200"}],
        "quality_commitments": [{"emp_code": "AR000143", "commitment_score": "0%"}],
        "Reporting_DOER_id": [{"emp_code": "AR000200"}],
        "Person_Accountable AS name": [{"Emp_Code": "AR000143", "name": "Me"}, {"Emp_Code": "AR000200", "name": "Team A"}],
    })


class Base(unittest.TestCase):
    def setUp(self):
        self.p = [mock.patch.object(tasks, "now", lambda: NOW), mock.patch.object(quality, "_config", lambda: CFG)]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()


class Rules(Base):
    def test_week_and_score(self):
        self.assertEqual(quality.qc_week(date(2026, 4, 5)), (1, "Week - 1"))
        self.assertEqual(quality.qc_week(date(2026, 4, 6))[0], 2)
        self.assertEqual(quality.week_bounds(37, 2026), (date(2026, 12, 7), date(2026, 12, 13)))
        self.assertEqual(quality.parse_week("last"), (2026, 36))
        self.assertEqual(quality.score_from(1, 4), -25.0)
        self.assertEqual(quality.score_from(0, 4), 0.0)
        self.assertEqual(quality.score_from(3, 1), -100.0)
        self.assertEqual(quality.q_label({"total": 8, "returns": 1, "score": -12.5}), "Task 08 | Return 01 | QWND -12.50%")
        with self.assertRaises(tasks.ScopeError):
            quality.parse_week("week 99")

    def test_visibility(self):
        self.assertIsNone(quality.visible_codes(scope("AR000623")))
        with patch_all(db()) as _:
            vis = quality.visible_codes(scope("AR000143"))
        self.assertEqual(vis, {"AR000143", "AR000200"})

    def test_team_tool_access(self):
        names = lambda s: {t["name"] for t in features.tools_for(s)}  # noqa: E731
        self.assertNotIn("quality_team_mis", names(scope("AR000143")))
        self.assertIn("quality_team_mis", names(scope("AR000143", is_hod=True)))
        self.assertIn("quality_my_score", names(scope("AR000143")))


class Reads(Base):
    def test_my_score(self):
        d = db()
        with patch_all(d):
            out = quality.run(scope("AR000143"), "91", "quality_my_score", {}, new_state())
        self.assertEqual(out["week"], "Week - 37")
        self.assertEqual(out["checked_tasks"], 4)          # ticket yes, reopen no, fms_x no, fms_y yes
        self.assertEqual(out["returns"], 2)
        self.assertEqual(out["qwnd_pct"], -50.0)
        self.assertEqual(out["commitment_for_next_week"], "0%")
        sj = next(q for q in d.queries if "FROM fms_x.task_updates u" in q)
        self.assertIn("u.from_stage IN ('P3')", sj)
        self.assertIn("u2.to_stage = u.from_stage", sj)
        self.assertIn("BETWEEN '2026-12-07' AND '2026-12-13'", sj)
        rq = next(q for q in d.queries if "FROM fms_y.task_updates t" in q)
        self.assertIn("decision IN ('Yes','No')", rq)

    def test_team_mis_scoped(self):
        with patch_all(db()):
            out = quality.run(scope("AR000143", is_hod=True), "91", "quality_team_mis", {"week": "this"}, new_state())
        codes = {r["emp_code"] for r in out["rows"]}
        self.assertEqual(codes, {"AR000143", "AR000200"})
        team_a = next(r for r in out["rows"] if r["emp_code"] == "AR000200")
        self.assertEqual((team_a["total_task"], team_a["total_return"]), (1, 0))


class Commit(Base):
    def test_out_of_scope_refused(self):
        with patch_all(db()):
            with self.assertRaises(tasks.ScopeError):
                quality.prepare_commitment(scope("AR000143", codes=["AR000143", "AR000300"]), "91",
                                           "AR000300", "this", "0%")

    def test_propose_and_write(self):
        d = db()
        with patch_all(d) as sent:
            out = quality.run(scope("AR000143"), "91", "prepare_quality_commitment", {"commitment": "0%"}, new_state())
            self.assertEqual(out["status"], "awaiting_confirmation")
            p = sent["store"]["pending.91"]
            self.assertEqual(p["action"], "feat:quality:commit")
            self.assertEqual(p["params"]["week_num"], 37)
            msg = features.execute(p["action"], p["params"], p["actor"], "91")
        self.assertIn("Week - 38", msg)
        ins = [(s, prm) for s, prm in d.writes if s.startswith("INSERT INTO alcovedb_2024.quality_commitments")]
        self.assertEqual(len(ins), 1)
        self.assertIn("ON DUPLICATE KEY UPDATE", ins[0][0])
        self.assertEqual(ins[0][1], ("AR000143", 2026, 37, 38, "0%", "", "AR000143"))

    def test_write_rechecks_scope(self):
        d = db()
        with patch_all(d):
            with self.assertRaises(writes.WriteError):
                quality.ACTIONS["commit"]({"emp": "AR000300", "fy_year": 2026, "week_num": 37, "commitment": "0%"},
                                          "AR000143", "91")
        self.assertFalse(any(s.startswith("INSERT") for s, _ in d.writes))


if __name__ == "__main__":
    unittest.main()
