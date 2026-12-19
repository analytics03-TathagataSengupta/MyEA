import contextlib
import unittest
from unittest import mock

import features
import features.exit_transfer as m
import tasks
from tests.fake import FakeCursor, FakeDB, new_state, patch_all, scope

PHONE = "919999999999"


def _columns(sql):
    cols = []
    for s, t, names in (("fms_x", "tasks", ("actual_emp_code", "emp_code", "status", "is_view")),
                        ("fms_x", "task_logs", ("actual_emp_code", "status")),
                        ("fms_ba_sangam", "tasks", ("hod_id", "actual_emp_id", "status")),
                        ("fms_con_sangam", "tasks", ("actual_emp_code", "status")),     # archive: skipped
                        ("cfg", "doers", ("emp_code",))):                               # no status
        cols += [{"s": s, "t": t, "c": c, "d": "varchar"} for c in names]
    return cols


def _counts(sql):
    low = " ".join(sql.split()).lower()
    if "fms_con_sangam" in low:
        return [{"n": 99}]
    if "find_in_set" in low and "not (" not in low:
        return [{"n": 1 if "`emp_code`" in low and "fms_x`.`tasks" in low else 0}]
    if "<> %s" in low:
        return [{"n": 0}]
    return [{"n": 3 if "`actual_emp_code`" in low or "`actual_emp_id`" in low or "cfg" in low else 0}]


def make_db(receiver_status="ACTIVE", leaver_status="ACTIVE"):
    return FakeDB({
        "INFORMATION_SCHEMA.COLUMNS": _columns,
        "SELECT COUNT(*) n": _counts,
        "LIMIT 1": [{"STATUS": receiver_status}],
        "SELECT STATUS FROM alcovedb_2024.employee_master": [{"STATUS": leaver_status}],
    })


def ro(db):
    @contextlib.contextmanager
    def cm():
        yield FakeCursor(db)
    return cm


FULL = scope("AR002251", "Owner", all_access=True)            # full access + portal Revoke list
FULL_NOT_REVOKE = scope("AR000979", "Director", all_access=True)


class ExitTransferTest(unittest.TestCase):
    def test_vendored_copy_imports(self):
        t = m.script()
        self.assertIn("actual_emp_code", t.CODE_COLS)
        self.assertTrue(callable(t.table_columns))

    def test_access_full_only(self):
        names = {t["name"] for t in features.tools_for(FULL)}
        self.assertTrue({"exit_transfer_preview", "prepare_exit_transfer"} <= names)
        names = {t["name"] for t in features.tools_for(scope("AR000143"))}
        self.assertFalse(names & {"exit_transfer_preview", "prepare_exit_transfer"})
        with self.assertRaises(tasks.ScopeError):
            features.run_tool(scope("AR000143"), PHONE, "exit_transfer_preview", {"from": "AR000001", "to": "AR000002"},
                              new_state())

    def test_preview_counts_and_read_only(self):
        db = make_db()
        with patch_all(db), mock.patch.object(m, "_ro_cursor", ro(db)):
            out = m.run(FULL, PHONE, "exit_transfer_preview", {"from": "AR002159", "to": "AR000326"}, new_state())
        self.assertEqual(out["from"]["code"], "AR002159")
        self.assertEqual(out["to"]["code"], "AR000326")
        joined = "\n".join(out["will_change"])
        self.assertIn("fms_x.tasks.actual_emp_code: 3 open task(s) reassigned", joined)
        self.assertIn("fms_x.tasks.emp_code: 1 open task pool(s) updated", joined)
        self.assertIn("fms_ba_sangam.tasks.actual_emp_id: 3", joined)
        self.assertNotIn("hod_id", joined)                 # HOD_LIVE_COLUMNS: derived, not rewritten
        self.assertNotIn("fms_con_sangam", joined + "\n".join(out["review_by_hand"]))   # archive schema
        review = "\n".join(out["review_by_hand"])
        self.assertIn("fms_x.task_logs.actual_emp_code: 3 row(s) - log/history table", review)
        self.assertIn("cfg.doers.emp_code: 3 row(s) - no status column", review)
        self.assertIn("INACTIVE", out["login"])
        self.assertEqual(out["open_rows_to_move"], 3 + 1 + 3)
        self.assertFalse([w for w, _ in db.writes if not w.lower().startswith("select")])   # SELECTs only

    def test_checklist_and_team(self):
        """Owner 19-Dec-2026: open checklist rows (no actual_date) and the recurring
        checklist items move; the leaver's team is listed, moved only on request."""
        def cols(sql):
            return [{"s": "alcove_checklist", "t": t, "c": c, "d": "varchar"}
                    for t in ("checklist_data", "checklist_data_formate") for c in ("EMP_ID", "actual_date")]
        team = [{"Emp_Code": "AR000181", "Person_Accountable": "Sagar Sanyal"}]
        db = FakeDB({"INFORMATION_SCHEMA.COLUMNS": cols,
                     "SELECT COUNT(*) n": lambda sql: [{"n": 0 if ("<> %s" in sql or "FIND_IN_SET" in sql) else 4}],
                     "WHERE UPPER(TRIM(`HOD_ID`))": team,
                     "LIMIT 1": [{"STATUS": "ACTIVE"}],
                     "SELECT STATUS FROM alcovedb_2024.employee_master": [{"STATUS": "ACTIVE"}]})
        args = {"from": "AR002245", "to": "AR000143", "keep_active": True}
        with patch_all(db), mock.patch.object(m, "_ro_cursor", ro(db)):
            out = m.run(FULL, PHONE, "exit_transfer_preview", args, new_state())
        joined = "\n".join(out["will_change"])
        self.assertIn("alcove_checklist.checklist_data.EMP_ID: 4 open task(s) reassigned", joined)
        self.assertIn("alcove_checklist.checklist_data_formate.EMP_ID: 4", joined)
        self.assertTrue(any("`actual_date` IS NULL" in w for w, _ in db.writes))
        self.assertIn("Sagar Sanyal (AR000181)", out["leaver_team"][0])
        self.assertIn("HOD_ID", "\n".join(out["review_by_hand"]))           # not moved without the flag
        db.writes.clear()
        with patch_all(db):
            m._apply(dict(src="AR002245", dst="AR000143", keep_active=True, move_reportees=True),
                     "AR002251", PHONE)
        upd = [(w, p) for w, p in db.writes if w.startswith("UPDATE alcovedb_2024.employee_master SET `HOD_ID`")]
        self.assertEqual(upd[0][1], ("AR000143", "AR002245", "AR002245"))
        self.assertTrue(any(w.startswith("UPDATE `alcove_checklist`.`checklist_data` SET `EMP_ID`")
                            for w, _ in db.writes))

    def test_same_person_refused(self):
        with patch_all(make_db()):
            with self.assertRaises(tasks.ScopeError):
                m.run(FULL, PHONE, "exit_transfer_preview", {"from": "AR000326", "to": "AR000326"}, new_state())

    def test_login_end_needs_revoke_list(self):
        db = make_db()
        with patch_all(db), mock.patch.object(m, "_ro_cursor", ro(db)):
            with self.assertRaises(tasks.ScopeError):
                m.run(FULL_NOT_REVOKE, PHONE, "prepare_exit_transfer", {"from": "AR002159", "to": "AR000326"},
                      new_state())
            out = m.run(FULL_NOT_REVOKE, PHONE, "prepare_exit_transfer",
                        {"from": "AR002159", "to": "AR000326", "keep_active": True}, new_state())
        self.assertEqual(out["status"], "awaiting_confirmation")
        self.assertIn("kept active", out["summary"])

    def test_propose_then_apply(self):
        db = make_db()
        with patch_all(db) as sent, mock.patch.object(m, "_ro_cursor", ro(db)):
            out = m.run(FULL, PHONE, "prepare_exit_transfer", {"from": "AR002159", "to": "AR000326"}, new_state())
            self.assertEqual(out["status"], "awaiting_confirmation")
            pend = sent["store"]["pending." + PHONE]
            self.assertEqual(pend["action"], "feat:exit_transfer:apply")
            self.assertEqual(db.writes, [w for w in db.writes if w[0].lower().startswith("select")])
            db.writes.clear()
            msg = features.execute(pend["action"], pend["params"], "AR002251", PHONE)
        sqls = [w for w, _ in db.writes]
        self.assertTrue(any(s.startswith("UPDATE `fms_x`.`tasks` SET `actual_emp_code` = %s") for s in sqls))
        pool_upd = [(s, p) for s, p in db.writes if s.startswith("UPDATE `fms_x`.`tasks` SET `emp_code` = IF(")]
        self.assertEqual(len(pool_upd), 1)
        self.assertEqual(pool_upd[0][1][:4], ["AR000326", "AR002159", "AR002159", "AR000326"])
        self.assertFalse(any("task_logs" in s and s.startswith("UPDATE") for s in sqls))
        self.assertTrue(any("SET STATUS = 'INACTIVE'" in s for s in sqls))
        self.assertTrue(any("emp_active_sessions SET Session_Token" in s for s in sqls))
        self.assertIn("Done: 7 open row(s)", msg)
        self.assertEqual(len(sent["wa"]), 1)
        self.assertIn("AR002159", sent["wa"][0][1])

    def test_apply_keep_active_leaves_login(self):
        db = make_db()
        with patch_all(db):
            m._apply({"src": "AR002159", "dst": "AR000326", "keep_active": True}, "AR000979", PHONE)
        self.assertFalse(any("INACTIVE'" in w and w.startswith("UPDATE") for w, _ in db.writes))

    def test_apply_rechecks(self):
        import writes
        db = make_db(receiver_status="INACTIVE")
        with patch_all(db):
            with self.assertRaises(writes.WriteError):
                m._apply({"src": "AR002159", "dst": "AR000326"}, "AR002251", PHONE)
            self.assertFalse(any(w.startswith("UPDATE") for w, _ in db.writes))
            with self.assertRaises(writes.WriteError):          # not on the full-access list
                m._apply({"src": "AR002159", "dst": "AR000326", "keep_active": True}, "AR000143", PHONE)
            with self.assertRaises(tasks.ScopeError):            # full access, not on the Revoke list
                m._apply({"src": "AR002159", "dst": "AR000326"}, "AR000979", PHONE)


if __name__ == "__main__":
    unittest.main()
