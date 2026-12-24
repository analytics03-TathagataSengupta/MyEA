import os
import unittest
from datetime import datetime
from unittest import mock

import features
import tasks
import writes
from features import pc_desk
from tests.fake import FakeDB, new_state, patch_all, scope

NOW = datetime(2026, 12, 7, 10, 0)          # a Monday
FMS_COLS = {"task_id", "status", "current_stage", "planned_end_time", "1st_planned_end_time",
            "actual_emp_code", "task_name", "is_view", "fms_name", "pc_update_stage"}


def desk_db(extra=None):
    routes = {
        "FROM `fms_x`.`tasks`": [
            {"source_db": "fms_x", "task_id": "1", "task_name": "Sat deadline", "current_stage": "P2",
             "planned_end_time": "2026-12-05 18:00:00", "first_planned": "2026-12-01 18:00:00",
             "fms_name": "FMS X", "doer_code": "AR000111"},
            {"source_db": "fms_x", "task_id": "2", "task_name": "Due today", "current_stage": "P1",
             "planned_end_time": "2026-12-07 08:00:00", "fms_name": "FMS X", "doer_code": "AR000111"},
            {"source_db": "fms_x", "task_id": "3", "task_name": "Promised later", "current_stage": "P1",
             "planned_end_time": "2026-12-01 08:00:00", "fms_name": "FMS X", "doer_code": "AR000111"},
            {"source_db": "fms_x", "task_id": "4", "task_name": "Inactive doer", "current_stage": "P1",
             "planned_end_time": "2026-12-01 08:00:00", "fms_name": "FMS X", "doer_code": "AR000999"},
            {"source_db": "fms_x", "task_id": "5", "task_name": "Old", "current_stage": "P1",
             "planned_end_time": "2026-03-01 08:00:00", "fms_name": "FMS X", "doer_code": "AR000111"}],
        "support_tickets": [], "checklist_data": [], "bill_erp_data": [], "gate_in_out": [], "rfi.rfi": [],
        "holidaylist": [],
        "IFNULL(STATUS": [{"c": "AR000999"}],
        "pc_followup": [{"id": 1, "source_db": "fms_x", "task_id": "3", "followup_no": 1,
                         "followup_date": "2026-12-20 18:00:00", "current_stage": "P1",
                         "created_at": "2026-12-02 10:00:00"}],
        "Person_Accountable AS name": [{"Emp_Code": "AR000111", "name": "Doer One"}],
    }
    routes.update(extra or {})
    return FakeDB(routes)


class Base(unittest.TestCase):
    def setUp(self):
        pc_desk._cache.update(at=0.0, data=None)
        self.p = [mock.patch.object(tasks, "now", lambda: NOW),
                  mock.patch.object(pc_desk, "_desk_dbs", lambda: {"fms_x": FMS_COLS})]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()
        pc_desk._cache.update(at=0.0, data=None)


class Access(Base):
    def test_only_desk_ids_get_tools(self):
        names = {t["name"] for t in features.tools_for(scope("AR001982"))}
        self.assertIn("pc_desk_list", names)
        self.assertIn("prepare_pc_followup", names)
        names = {t["name"] for t in features.tools_for(scope("AR000143", all_access=True, is_hod=True))}
        self.assertIn("pc_desk_list", names)              # full access reads all (owner, 24-Dec-2026)
        self.assertNotIn("prepare_pc_followup", names)    # the follow-up stays with the desk

    def test_run_refuses_non_desk(self):
        with self.assertRaises(tasks.ScopeError):
            pc_desk.run(scope("AR000143"), "91", "pc_desk_list", {}, new_state())

    def test_alias_on_desk(self):
        s = scope("AR000001")
        s.me["aliases"] = ["AR002219"]
        self.assertEqual(pc_desk.desk_code(s), "AR002219")


class DeskList(Base):
    def test_due_day_rule(self):
        hol = frozenset()
        self.assertEqual(str(pc_desk.due_on(datetime(2026, 12, 5, 18), hol)), "2026-12-07")   # Sat -> Mon
        self.assertEqual(str(pc_desk.due_on(datetime(2026, 12, 4, 18), frozenset({datetime(2026, 12, 5).date()}))),
                         "2026-12-07")                                                     # holiday + Sunday
        self.assertIsNone(pc_desk.due_on(None, hol))

    def test_list_shape_and_rules(self):
        db = desk_db()
        with patch_all(db):
            out = pc_desk.run(scope("AR001982"), "91", "pc_desk_list", {}, new_state())
        refs = [r["ref"] for r in out["rows"]]
        self.assertEqual(refs, ["fms_x|1"])        # 2 not due yet, 3 promised later, 4 inactive, 5 pre-April
        row = out["rows"][0]
        self.assertEqual(row["doer"], "Doer One")
        self.assertEqual(row["days_over"], 1)
        self.assertEqual(out["by_source"], {"FMS X": 1})
        self.assertTrue(any("FROM `fms_x`.`tasks`" in q and "LOWER(`status`) = 'pending'" in q
                            and "`is_view` = 1" in q for q in db.queries))

    def test_failed_source_listed(self):
        def boom(sql):
            raise RuntimeError("no access to bill_erp_data")
        db = desk_db({"bill_erp_data": boom})
        db.routes = {"bill_erp_data": boom, **db.routes}
        with patch_all(db):
            out = pc_desk.desk_list()
        self.assertTrue(any(f.startswith("ERP Bill") for f in out["sources_failed"]))


class Prepare(Base):
    def test_not_on_desk_refused(self):
        with patch_all(desk_db()):
            with self.assertRaises(tasks.ScopeError):
                pc_desk.prepare_followup(scope("AR001982"), "91", "fms_x|2", "2026-12-09 18:00")

    def test_past_and_floor_and_time_required(self):
        with patch_all(desk_db()):
            for nxt in ("2026-12-06 18:00", "2026-12-09"):
                with self.assertRaises(tasks.ScopeError):
                    pc_desk.prepare_followup(scope("AR001982"), "91", "fms_x|1", nxt)
            with self.assertRaises(tasks.ScopeError):                    # not after the deadline
                pc_desk.prepare_followup(scope("AR001982"), "91", "fms_x|1", "2026-12-05 17:00")

    def test_propose(self):
        with patch_all(desk_db()) as sent:
            out = pc_desk.run(scope("AR001982"), "91", "prepare_pc_followup",
                              {"ref": "fms_x|1", "next_datetime": "2026-12-09 18:00", "remark": "vendor late"},
                              new_state())
        self.assertEqual(out["status"], "awaiting_confirmation")
        p = sent["store"]["pending.91"]
        self.assertEqual(p["action"], "feat:pc_desk:followup")
        self.assertEqual(p["actor"], "AR001982")
        self.assertEqual(p["params"], {"source_db": "fms_x", "task_id": "1", "next": "2026-12-09 18:00",
                                       "remark": "vendor late"})
        self.assertIn("R1", out["summary"])

    def test_bad_ref(self):
        with self.assertRaises(tasks.ScopeError):
            pc_desk._parse_ref("fms_x|1; DROP")
        with self.assertRaises(tasks.ScopeError):
            pc_desk._parse_ref("bad db|1")


def write_db(snap_planned="2026-12-05 18:00:00", known=True, rowcount=1):
    cols = [{"COLUMN_NAME": c, "n": 255 if c in ("task_name", "fms_name") else None}
            for c in FMS_COLS | {"to_stage", "actual_time", "remark", "updated_by", "updated_at"}]
    return FakeDB({
        "INFORMATION_SCHEMA.TABLES": [{"1": 1}] if known else [],
        "INFORMATION_SCHEMA.COLUMNS": cols,
        "FROM `fms_x`.`tasks` WHERE task_id": [{
            "task_id": 1, "task_name": "Sat deadline", "from_stage": None, "current_stage": "P2",
            "planned_end_time": snap_planned, "first_planned": "2026-12-01 18:00:00",
            "created_at": "2026-11-20 10:00:00", "fms_name": "raw", "actual_emp_code": "AR000111",
            "hod_emp_code": "AR000222", "stage_entered": None}],
        "MAX(followup_date)": [{"last_fu": None}],
        "COUNT(CASE": [{"cnt": 0, "fp": None}],
        "MAX(followup_no)": [{"mx": 2}],
        "SELECT fms_name FROM": [{"fms_name": "FMS X"}],
        "holidaylist": [],
        "checklist_data": [],
    }, rowcount=rowcount)


class Action(Base):
    P = {"source_db": "fms_x", "task_id": "1", "next": "2026-12-09 18:00", "remark": "r"}

    def test_actor_rechecked(self):
        db = write_db()
        with patch_all(db):
            msg = pc_desk.ACTIONS["followup"](self.P, "AR000143", "91")
        self.assertIn("Not saved", msg)
        self.assertEqual(db.writes, [])

    def test_fms_write(self):
        db = write_db()
        with patch_all(db):
            msg = features.execute("feat:pc_desk:followup", self.P, "AR001982", "91")
        self.assertIn("Revision R1 logged for Task #1", msg)
        sqls = [s for s, _ in db.writes]
        ins = [(s, p) for s, p in db.writes if s.startswith("INSERT INTO `pc_followup`.`followups`")]
        self.assertEqual(len(ins), 1)
        prm = ins[0][1]
        self.assertEqual(prm[0:3], ("fms_x", "1", "FMS X"))
        self.assertEqual(prm[5:7], ("AR000111", "AR000222"))
        self.assertEqual(prm[8], 3)                                   # max(cnt, max_no) + 1
        self.assertEqual(prm[9], datetime(2026, 12, 9, 18, 0))
        self.assertEqual(prm[11], "AR001982")
        upd = [(s, p) for s, p in db.writes if s.startswith("UPDATE `fms_x`.`tasks`")]
        self.assertEqual(len(upd), 1)
        self.assertIn("`1st_planned_end_time` = COALESCE(`1st_planned_end_time`, `planned_end_time`)", upd[0][0])
        self.assertIn("current_stage <=> %s AND is_view = 1", upd[0][0])
        self.assertEqual(upd[0][1], (datetime(2026, 12, 9, 18, 0), "R1", 1, "P2"))
        self.assertTrue(any(s.startswith("INSERT INTO `fms_x`.`pc_updates`") for s in sqls))
        self.assertTrue(any(s.startswith("INSERT INTO `fms_x`.`task_updates`") for s in sqls))
        self.assertFalse(any(s.upper().startswith("DELETE") for s in sqls))

    def test_desk_day_rechecked_in_write(self):
        db = write_db(snap_planned="2026-12-07 08:00:00")
        with patch_all(db):
            with self.assertRaises(writes.WriteError) as cm:
                pc_desk.ACTIONS["followup"](self.P, "AR001982", "91")
        self.assertIn("not on the Master PC desk yet", str(cm.exception))
        self.assertFalse(any(s.startswith("INSERT") for s, _ in db.writes))

    def test_earlier_than_deadline_refused(self):
        db = write_db()
        db.routes["MAX(followup_date)"] = [{"last_fu": "2026-12-10 18:00:00"}]     # an earlier promise
        with patch_all(db):
            with self.assertRaises(writes.WriteError) as cm:
                pc_desk.ACTIONS["followup"](self.P, "AR001982", "91")
        self.assertIn("later than the last follow-up date", str(cm.exception))

    def test_unknown_schema_refused(self):
        db = write_db(known=False)
        with patch_all(db):
            with self.assertRaises(writes.WriteError):
                pc_desk.ACTIONS["followup"](self.P, "AR001982", "91")

    def test_checklist_newer_repetition(self):
        db = FakeDB({"holidaylist": [], "AND dates > %s": [{"1": 1}],
                     "FROM alcove_checklist.checklist_data WHERE id": [{
                         "task_id": 9, "task_name": "T", "current_stage": "Freq D",
                         "planned_end_time": "2026-12-01 10:00:00", "first_planned": "2026-12-01 10:00:00",
                         "actual_emp_code": "AR000111", "_freq": "D"}]})
        with patch_all(db):
            with self.assertRaises(writes.WriteError):
                pc_desk.ACTIONS["followup"]({"source_db": "checklist", "task_id": "9", "next": ""}, "AR001982", "91")

    def test_ticket_write_only_central_store(self):
        db = FakeDB({"holidaylist": [], "FROM alcovedb_2024.support_tickets": [{
            "task_id": 7, "task_name": "T", "current_stage": "Pending", "planned_end_time": "2026-12-04 10:00:00",
            "first_planned": "2026-12-04 10:00:00", "actual_emp_code": "AR000111"}],
            "MAX(followup_date)": [{"last_fu": None}], "COUNT(CASE": [{"cnt": 1, "fp": None}],
            "MAX(followup_no)": [{"mx": 1}]})
        with patch_all(db):
            msg = pc_desk.ACTIONS["followup"]({"source_db": "support_ticket", "task_id": "7",
                                               "next": "2026-12-09 18:00"}, "AR001982", "91")
        self.assertIn("R2", msg)
        w = [s for s, _ in db.writes if not s.startswith("SELECT")]
        self.assertEqual(len(w), 1)
        self.assertTrue(w[0].startswith("INSERT INTO `pc_followup`.`followups`"))


class Job(unittest.TestCase):
    def test_when(self):
        sat = datetime(2026, 12, 12, 9, 30)
        with mock.patch.dict(os.environ, {"PC_MORNING_LIST": ""}):
            self.assertFalse(pc_desk.morning_when(sat))
        with mock.patch.dict(os.environ, {"PC_MORNING_LIST": "1"}):
            self.assertTrue(pc_desk.morning_when(sat))
            self.assertFalse(pc_desk.morning_when(datetime(2026, 12, 13, 9, 30)))   # Sunday
            self.assertFalse(pc_desk.morning_when(datetime(2026, 12, 12, 9, 31)))

    def test_run_off_by_default_and_sends_when_on(self):
        with mock.patch.dict(os.environ, {"PC_MORNING_LIST": ""}), patch_all(FakeDB()) as sent:
            pc_desk.morning_run(NOW)
        self.assertEqual(sent["wa"], [])
        data = {"as_of": NOW, "rows": [], "failed": [], "holidays": frozenset()}
        with mock.patch.dict(os.environ, {"PC_MORNING_LIST": "1"}), patch_all(FakeDB({"holidaylist": []})) as sent, \
                mock.patch.object(pc_desk, "desk", lambda force=False: data):
            pc_desk.morning_run(NOW)
        self.assertEqual(len(sent["wa"]), len(pc_desk.DESK))

    def test_job_registered(self):
        self.assertIn("pc_morning_list", [j.name for j in features.jobs()])


if __name__ == "__main__":
    unittest.main()
