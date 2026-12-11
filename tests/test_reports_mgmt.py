import unittest
from datetime import date, datetime, timedelta
from unittest import mock

import features
import features.insights as ins
import features.quality as qual
import features.reports_mgmt as m
import pdf_report
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
NOW = datetime(2026, 12, 11, 12, 0)
BOSS = scope("AR002251", "Owner", all_access=True)
HOD = scope("AR000500", "Hod Person", codes={"AR000500", "AR000501", "AR000502", "AR000700"}, is_hod=True)
PLAIN = scope("AR000501", "Asha Roy")

PEOPLE = {"AR000500": {"name": "Hod Person", "department": "Civil", "hod": "", "rdoer": "", "active": True},
          "AR000501": {"name": "Asha Roy", "department": "Civil", "hod": "AR000500", "rdoer": "", "active": True},
          "AR000502": {"name": "Bimal Das", "department": "Civil Billing", "hod": "AR000500", "rdoer": "",
                       "active": True},
          "AR000900": {"name": "Other Dept", "department": "Purchase", "hod": "", "rdoer": "", "active": True}}


def item(kind, src, stage, doers, days_over, tid="1", db="fms_purchase_26"):
    dl = NOW - timedelta(days=days_over) if days_over is not None else NOW + timedelta(days=2)
    return {"kind": kind, "source": src, "db": db, "task_id": tid, "task": f"Task {tid}", "stage": stage,
            "doers": tuple(doers), "deadline": dl, "created": dl - timedelta(days=3), "days_over": days_over}


ITEMS = [item("FMS", "FMS - PURCHASE", "P3", ["AR000501"], 40, "1"),
         item("FMS", "FMS - PURCHASE", "P3", ["AR000501"], 5, "2"),
         item("Delegation", "Delegation", "", ["AR000502"], 100, "3", "delegation"),
         item("Support Ticket", "Support Ticket", "Pending", ["AR000900"], None, "4", "support"),
         item("Checklist", "Checklist", "Freq D", [], 2, "5", "checklist")]
BN = {"top_bottlenecks": [{"rank": 1, "source": "FMS - PURCHASE", "step": "P3", "step_title": "Release PO",
                           "pending": 2, "overdue": 2, "oldest_days_overdue": 40, "delay_load_days": 45,
                           "how_to_clear": ["Asha Roy holds 100% (2 of 2): add a backup."]}]}
LAST_TABLE = {"title": "x", "columns": ["Rank", "Name", "Department", "Due", "Done", "On time", "Late", "Not done",
                                         "On time %", "Pending now", "Overdue now", "Oldest overdue (days)",
                                         "FMS steps done"],
              "rows": [[1, "Asha Roy", "Civil", 20, 18, 15, 3, 2, 75.0, 2, 2, 40, 4]]}


def fake_scorecard(sc, **kw):
    if kw.get("state") is not None:
        kw["state"]["last_table"] = LAST_TABLE
    fake_scorecard.calls.append((sc, kw))
    return {"ranking": []}


def bucket_rows(sql):
    if "AS dept" in sql:
        return [{"dept": "Civil", "bk": "2026-11", "total": 40, "done": 36, "late": 6},
                {"dept": "Civil", "bk": "2026-10", "total": 40, "done": 38, "late": 2},
                {"dept": "Purchase", "bk": "2026-11", "total": 12, "done": 10, "late": 1}]
    return [{"emp": "AR000501", "bk": "2026-11-30", "total": 10, "done": 9, "late": 1},
            {"emp": "AR000501", "bk": "2026-12-07", "total": 8, "done": 6, "late": 2}]


FLOW = [{**{f"opened_{i}": 10 + i for i in range(6)}, **{f"closed_{i}": 8 + i for i in range(6)},
         **{f"open_end_{i}": 30 + i for i in range(6)}}]
QROWS = [{"emp_code": "AR000501", "fms_name": "FMS - PURCHASE", "decision": "No", "task_id": "9", "from_stage": "P2",
          "week_label": "Week - 36", "actual_time": datetime(2026, 12, 2, 10)},
         {"emp_code": "AR000501", "fms_name": "FMS - PURCHASE", "decision": "Yes", "task_id": "8", "from_stage": "P2",
          "week_label": "Week - 36", "actual_time": datetime(2026, 12, 2, 11)}]


def routes():
    return {"AS opened_0": FLOW, "AS bk": bucket_rows, "em_report_score": [{"week_num": "Week - 37", "score": -5}],
            "THEN 'given'": [{"dir": "given", "total": 3, "done": 1, "late": 0, "open_now": 2},
                             {"dir": "received", "total": 5, "done": 4, "late": 1, "open_now": 1}]}


class Base(unittest.TestCase):
    snap_items = ITEMS

    def setUp(self):
        fake_scorecard.calls = []
        snap = {"as_of": NOW, "items": list(self.snap_items), "failed": []}
        patches = [
            mock.patch.object(tasks, "now", lambda: NOW),
            mock.patch.object(ins, "snapshot", lambda force=False: snap),
            mock.patch.object(ins, "bottlenecks", lambda sc, **k: BN),
            mock.patch.object(ins, "scorecard", fake_scorecard),
            mock.patch.object(ins, "fms_completions", lambda a, b: (
                [{"db": "fms_purchase_26", "step": "P3", "doer": "AR000501", "n": 4, "on_time": 3}], [])),
            mock.patch.object(ins, "fms_steps", lambda: {("fms_purchase_26", "P3"): {"title": "Release PO"}}),
            mock.patch.object(ins, "fms_defs", lambda: [{"task_db": "fms_purchase_26", "title": "FMS - PURCHASE"}]),
            mock.patch.object(ins, "people", lambda codes: {c: PEOPLE.get(c, {"name": c, "department": ""})
                                                            for c in codes}),
            mock.patch.object(qual, "all_rows", lambda a, b, sc=None: (
                [r for r in QROWS if sc is None or r["emp_code"] in sc], [])),
            mock.patch.object(tasks, "_codes_where", lambda where: {"AR000501", "AR000502", "AR000999"}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.built = []
        real = pdf_report.build

        def spy(title, subtitle="", sections=None, prepared_for=""):
            out = real(title, subtitle, sections, prepared_for)
            self.built.append((title, sections, out))
            return out
        p = mock.patch.object(pdf_report, "build", spy)
        p.start()
        self.addCleanup(p.stop)

    def call(self, sc, tool, args, db=None):
        db = db or FakeDB(routes())
        st = new_state()
        with patch_all(db) as sent:
            out = features.run_tool(sc, PHONE, tool, args, st)[1]
        return out, st, db, sent

    def charts(self):
        return [c for s in self.built[-1][1] for c in s.get("charts") or []]


class Tools(Base):
    def test_registered_and_access_rules(self):
        with patch_all(FakeDB()):
            names = {t["name"] for t in features.tools_for(BOSS)}
            hod = {t["name"] for t in features.tools_for(HOD)}
            plain = {t["name"] for t in features.tools_for(PLAIN)}
        self.assertTrue({"report_mis_pack", "report_department", "report_person"} <= names)
        self.assertIn("report_department", hod)
        self.assertNotIn("report_mis_pack", hod)
        self.assertNotIn("report_department", plain)
        self.assertIn("report_person", plain)
        with self.assertRaises(tasks.ScopeError):
            self.call(PLAIN, "report_mis_pack", {})
        with self.assertRaises(tasks.ScopeError):
            self.call(PLAIN, "report_department", {"department": "Civil"})

    def test_mis_pack(self):
        out, st, db, sent = self.call(BOSS, "report_mis_pack", {"month": "Nov 2026"})
        self.assertEqual(out["month"], "November 2026")
        self.assertEqual(len(out["summary"]), 5)
        self.assertEqual(out["pdf"], "attached")
        self.assertTrue(st["files"][0][2] == "application/pdf" and st["files"][0][0][:4] == b"%PDF")
        types = {c["type"] for c in self.charts()}
        self.assertTrue({"bar", "line", "stacked", "hbar"} <= types)
        self.assertTrue(any("over 90 days" in a for a in out["needs_attention"]))
        self.assertTrue(any("no doer" in a for a in out["needs_attention"]))
        self.assertIn("reports_mgmt.pending.2026-12", sent["store"])
        # department roll-up joins the employee master; the fake answers each of the 3 sources
        # alike, so Civil Nov = 3 x (40 due, 36 done, 6 late) -> 75%, Oct 3 x (40, 38, 2) -> 90%
        self.assertTrue(any("AS dept" in q and "GROUP BY emp, bk" in q for q in db.queries))
        dep = next(s for s in self.built[-1][1] if s["heading"].startswith("On-time % by department"))
        self.assertEqual(dep["table"]["rows"][0][:5], ["Civil", 120, 108, 90, "75%"])
        self.assertEqual(dep["table"]["rows"][0][6], "-15.0")

    def test_mis_pack_month_on_month_from_record(self):
        db = FakeDB(routes())
        st = new_state()
        with patch_all(db) as sent:
            sent["store"]["reports_mgmt.pending.2026-11"] = {"as_of": "2026-11-30 10:00",
                                                             "by": {"FMS - PURCHASE": [1, 1], "Delegation": [4, 4]}}
            out = features.run_tool(BOSS, PHONE, "report_mis_pack", {}, st)[1]
        self.assertIn("recorded 2026-11-30", out["compared_with"])
        pend = next(s for s in self.built[-1][1] if s["heading"] == "Pending by FMS / source")
        row = next(r for r in pend["table"]["rows"] if r[0] == "FMS - PURCHASE")
        self.assertEqual(row[1:4], [1, 2, 1])
        self.assertEqual(len(pend["charts"][0]["series"]), 2)

    def test_mis_pack_bad_month(self):
        with self.assertRaises(tasks.ScopeError):
            self.call(BOSS, "report_mis_pack", {"month": "2027-03"})
        with self.assertRaises(tasks.ScopeError):
            self.call(BOSS, "report_mis_pack", {"month": "2025-01"})

    def test_department_full_access(self):
        with mock.patch.object(ins, "_department_codes", lambda sc, d: ["AR000501", "AR000502"]):
            out, st, db, _ = self.call(BOSS, "report_department", {"department": "Civil", "excel": True})
        self.assertEqual(out["people"], 2)
        self.assertEqual(out["pending_now"], 3)          # items of AR000501 / AR000502 only
        self.assertEqual(fake_scorecard.calls[0][1]["department"], "Civil")
        self.assertEqual(sum(1 for c in self.charts() if c["type"] == "line"), 2)
        person = next(s for s in self.built[-1][1] if s["heading"] == "Per person")
        self.assertEqual(person["table"]["rows"][0][0], "Asha Roy")
        self.assertEqual(out["pdf"], "attached")
        self.assertIn(out["excel"], ("attached", "Excel needs openpyxl on the bot server; not installed."))

    def test_department_hod_own_team_only(self):
        out, st, db, _ = self.call(HOD, "report_department", {})
        self.assertEqual(out["department"], "your team")
        # AR000999 is under the HOD in the master but outside the asker's scope: left out
        sc = fake_scorecard.calls[0][0]
        self.assertEqual(sc.codes, {"AR000500", "AR000501", "AR000502"})
        self.assertFalse(sc.all_access)
        out, *_ = self.call(HOD, "report_department", {"department": "billing"})
        self.assertEqual(out["people"], 1)
        with self.assertRaises(tasks.ScopeError):
            self.call(HOD, "report_department", {"department": "Purchase"})

    def test_person(self):
        with mock.patch.object(ins, "resolve_fuzzy", lambda sc, w: (["AR000501"], None)):
            out, st, db, _ = self.call(HOD, "report_person", {"person": "Asha"})
        self.assertEqual(out["person"], "Asha Roy")
        self.assertEqual(out["open_now"], 2)
        self.assertTrue(any("FMS steps completed: 4, 75%" in s for s in out["summary"]))
        self.assertTrue(any("1 returns of 2" in s for s in out["summary"]))
        self.assertTrue(any("given 3 (2 open), received 5 (1 open)" in s for s in out["summary"]))
        em = next(s for s in self.built[-1][1] if s["heading"].startswith("EM history"))
        self.assertTrue(any(r[-1] == "-5" for r in em["table"]["rows"]))
        self.assertGreaterEqual(sum(1 for c in self.charts() if c["type"] == "line"), 2)

    def test_person_out_of_scope_refused(self):
        db = FakeDB({"Employee_Master": []})
        with self.assertRaises(tasks.ScopeError):
            self.call(PLAIN, "report_person", {"person": "AR000900"}, db)

    def test_person_ambiguous(self):
        with mock.patch.object(ins, "resolve_fuzzy", lambda sc, w: (["AR000501", "AR000502"], None)):
            with self.assertRaises(tasks.ScopeError):
                self.call(HOD, "report_person", {"person": "a"})

    def test_failed_source_listed_not_fatal(self):
        def boom(*a, **k):
            raise RuntimeError("quality down")
        with mock.patch.object(qual, "all_rows", boom), \
                mock.patch.object(ins, "resolve_fuzzy", lambda sc, w: (["AR000501"], None)):
            out, *_ = self.call(HOD, "report_person", {"person": "me"})
        self.assertTrue(any("quality" in f for f in out["sources_failed"]))


class Empty(Base):
    snap_items = []

    def test_empty_everything(self):
        db = FakeDB({})
        with mock.patch.object(ins, "bottlenecks", lambda sc, **k: {"top_bottlenecks": []}), \
                mock.patch.object(qual, "all_rows", lambda a, b, sc=None: ([], [])), \
                mock.patch.object(ins, "fms_completions", lambda a, b: ([], [])):
            out, st, *_ = self.call(BOSS, "report_mis_pack", {"month": "last"}, db)
            self.assertEqual(out["pending_now"], 0)
            self.assertTrue(st["files"][0][0].startswith(b"%PDF"))
            with mock.patch.object(ins, "resolve_fuzzy", lambda sc, w: (["AR000501"], None)):
                out, st, *_ = self.call(HOD, "report_person", {"person": "Asha"}, db)
            self.assertEqual(out["open_now"], 0)
            self.assertTrue(st["files"][0][0].startswith(b"%PDF"))
            out, st, *_ = self.call(HOD, "report_department", {"department": "team"}, db)
            self.assertEqual(out["overdue_now"], 0)


class Helpers(unittest.TestCase):
    def test_parse_month(self):
        t = date(2026, 12, 11)
        self.assertEqual(m.parse_month("", t), (2026, 11))
        self.assertEqual(m.parse_month("this", t), (2026, 12))
        self.assertEqual(m.parse_month("2026-09", t), (2026, 9))
        self.assertEqual(m.parse_month("10/2026", t), (2026, 10))
        self.assertEqual(m.parse_month("august", t), (2026, 8))
        self.assertEqual(m.parse_month("Nov 26", t), (2026, 11))
        with self.assertRaises(tasks.ScopeError):
            m.parse_month("someday", t)

    def test_bucketed_sql_keeps_insights_rules(self):
        for kind in ("checklist", "delegation", "ticket"):
            base, _ = ins._agg_sql(kind, "'2026-10-01 00:00:00'", "'2026-12-11 12:00:00'", "'AR000501'")
            sql, _ = m.bucketed_sql(kind, "'2026-10-01 00:00:00'", "'2026-12-11 12:00:00'", "'AR000501'", "week")
            self.assertIn(base.split(" FROM ", 1)[1].rsplit("GROUP BY emp", 1)[0], sql)
            self.assertTrue(sql.endswith("GROUP BY emp, bk"))
            self.assertIn("WEEKDAY", sql)

    def test_job_off_by_default_and_sends_when_on(self):
        job = m.JOBS[0]
        self.assertEqual(job.name, "mis_pack_monthly")
        first = datetime(2026, 12, 1, 10, 5)
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("MIS_PACK_MONTHLY", None)
            self.assertFalse(job.when(first))
            from features import owner_admin
            self.assertEqual(owner_admin.job_flag(job), ("MIS_PACK_MONTHLY", False))
        with mock.patch.dict("os.environ", {"MIS_PACK_MONTHLY": "1"}):
            self.assertTrue(job.when(first))
            self.assertFalse(job.when(datetime(2026, 12, 2, 10, 5)))
            self.assertEqual(job.key(first), "2026-12")
            fake = mock.Mock(return_value=({"month": "November 2026", "as_of": "01 Dec 2026", "summary": ["a"]},
                                           [{"heading": "x", "text": "y"}], []))
            from features import owner_admin
            with mock.patch.object(m, "mis_pack", fake), \
                    mock.patch.object(owner_admin, "owner_phones", lambda: ["919000000001"]), \
                    patch_all(FakeDB()) as sent:
                res = job.run(first)
            self.assertEqual(res, [("0001", "sent")])
            self.assertEqual(sent["docs"], [("919000000001", "MIS_November_2026.pdf")])
            self.assertEqual(fake.call_args[0][1], "2026-11")
            self.assertTrue(fake.call_args[0][0].all_access)


if __name__ == "__main__":
    unittest.main()
