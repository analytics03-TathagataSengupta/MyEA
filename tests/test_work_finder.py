import json
import re
import unittest
from unittest import mock

import actions
import features
import features.work_finder as m
import tasks
import writes
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"
ME = scope("AR000143", "Asker")
ADMIN = scope("AR001982", "Sangita Ghosh")

COLS = {db: {"task_id", "task_name", "task_details", "current_stage", "status", "planned_end_time", "project",
             "actual_emp_id", "emp_id", "created_emp_id", "created_at", "actual_time", "remark", "fms_name",
             "is_view"}
        for db in ("new_labour_creation_fms", "new_material_creation_fms", "sales_planned_site_visit_fms",
                   "fms_boq_estimation_26", "fms_amendment_requisition_all_project", "fms_triveni_cam_petty_cash",
                   "new_material_creation_triveni_fms", "fms_ba_triveni_mall", "help_slip", "new_task_creation_fms")}

DEFS = [
    {"fms_id": 15, "fms_key": "new_labour_creation_fms", "title": "FMS - NEW LABOUR CREATION",
     "task_db": "new_labour_creation_fms", "current_version": 1},
    {"fms_id": 16, "fms_key": "new_material_creation_fms", "title": "FMS - NEW MATERIAL CREATION",
     "task_db": "new_material_creation_fms", "current_version": 1},
    {"fms_id": 12, "fms_key": "sales_planned_site_visit_fms", "title": "FMS - SALES (PLANNED CLIENT SITE VISIT)",
     "task_db": "sales_planned_site_visit_fms", "current_version": 1},
    {"fms_id": 2, "fms_key": "fms_boq", "title": "FMS - PREPARATION OF BOQ",
     "task_db": "fms_boq_estimation_26", "current_version": 1},
    {"fms_id": 71, "fms_key": "fms_estimation", "title": "FMS - ESTIMATION",
     "task_db": "fms_boq_estimation_26", "current_version": 1},
    {"fms_id": 21, "fms_key": "wo_new_amendment_requisition_all_project",
     "title": "FMS - NEW WO / AMENDMENT REQUISITION - ALL PROJECT",
     "task_db": "fms_amendment_requisition_all_project", "current_version": 2},
    {"fms_id": 36, "fms_key": "petty_cash_triveni_cam", "title": "FMS - PETTY CASH RE FURNISHING - NEW KOLKATA TRIVENI CAM",
     "task_db": "fms_triveni_cam_petty_cash", "current_version": 1},
    {"fms_id": 23, "fms_key": "new_material_creation_triveni_fms",
     "title": "FMS - NEW MATERIAL CREATION - NEW KOLKATA TRIVENI - CAM",
     "task_db": "new_material_creation_triveni_fms", "current_version": 1},
    {"fms_id": 58, "fms_key": "ba_triveni_mall", "title": "FMS - CONSOLIDATED BUDGET VS ACTUAL - TRIVENI MALL",
     "task_db": "fms_ba_triveni_mall", "current_version": 1},
    {"fms_id": 17, "fms_key": "new_task_creation_fms", "title": "FMS - NEW TASK CREATION / MODIFICATION",
     "task_db": "new_task_creation_fms", "current_version": 1},
]


def T(db, tid, task, **k):
    r = {"db": db, "task_id": tid, "task": task, "fms": k.pop("fms", None), "project": k.pop("project", "NEW KOLKATA - SANGAM"),
         "status": k.pop("status", "Pending"), "stage": k.pop("stage", "P2"), "live": k.pop("live", 1),
         "details": k.pop("details", None), "planned": k.pop("planned", "2026-12-20 18:00:00"),
         "doer": k.pop("doer", "AR000500"), "pool": k.pop("pool", "AR000500"), "raiser": k.pop("raiser", "AR000600"),
         "created": "2026-12-01 10:00:00", "moved": "2026-12-05 10:00:00", "since": "2026-12-05 10:00:00",
         "remark": k.pop("remark", None)}
    r.update(k)
    return r


NAMES = {"AR000500": "Doer Person", "AR000600": "Raiser Person", "AR000700": "Hod Person",
         "AR000080": "Canceller Person", "AR001982": "Sangita Ghosh", "AR000143": "Asker"}


class World:
    """One fake database answering every query the module (and tracker) sends."""

    def __init__(self, rows=(), hist=None, cancels=(), access=(), def_access=(), steps=(), pds=(), decs=(),
                 vals=(), tickets=(), delegs=(), hods=None, tc=None):
        self.rows, self.hist, self.cancels = list(rows), hist or {}, list(cancels)
        self.access, self.def_access, self.steps, self.pds, self.decs = access, def_access, steps, pds, decs
        self.vals, self.tickets, self.delegs = vals, tickets, delegs
        self.hods, self.tc = hods or {"AR000500": "AR000700"}, tc

    def __call__(self, sql):
        s = " ".join(sql.split())
        low = s.lower()
        if "fms_task_cancellations" in low:
            return [c for c in self.cancels if f"'{c['source_db']}'" in s and f"'{c['task_id']}'" in s]
        if "fms_definition_access" in low and "fms_access" not in low.replace("fms_definition_access", ""):
            return list(self.def_access)
        if "fms_access" in low:
            out = [a for a in self.access if f"'{a['emp_code']}'" in s]
            if "role = 'admin'" in low:
                out = [a for a in out if a.get("role") == "admin"]
            return [{"ok": 1, **a} for a in out]
        if "tracker_config" in low:
            return [{"tracker_config": json.dumps(self.tc or {})}]
        if "fms_definition" in low:
            m_ = re.search(r"task_db = '([a-z0-9_]+)'", s)
            return [d for d in DEFS if not m_ or d["task_db"] == m_.group(1)]
        if "fms_task_version" in low:
            return []
        if "fms_step_decision" in low:
            return list(self.decs)
        if "fms_step_project_doer" in low:
            return list(self.pds)
        if "fms_edge" in low:
            return []
        if "fms_step" in low:
            return list(self.steps)
        if "fms_task_value" in low:
            return list(self.vals)
        if "hod_id from" in low:
            c = re.search(r"Emp_Code = '(AR\d{6})'", s).group(1)
            return [{"HOD_ID": self.hods.get(c, "")}]
        if "e.emp_code" in low:
            c = re.search(r"e\.Emp_Code = '(AR\d{6})'", s)
            return [{"Emp_Code": c.group(1), "name": NAMES.get(c.group(1), "X")}] if c else []
        if "employee_master" in low:
            return [{"Emp_Code": c, "name": n} for c, n in NAMES.items() if f"'{c}'" in s]
        if "support_tickets" in low:
            return list(self.tickets)
        if "delegation_tasks" in low:
            return list(self.delegs)
        if "mom.tasks" in low:
            return []
        if "task_updates" in low:
            m_ = re.search(r"`([a-z0-9_]+)`\.`task_updates`", s)
            return list(self.hist.get(m_.group(1), [])) if m_ and "select *" in low else []
        if "`.`tasks`" in s:
            out = []
            for r in self.rows:
                if f"`{r['db']}`.`tasks`" not in s:
                    continue
                ids = re.findall(r"`task_id` = (\d+)", s)
                ins = re.findall(r"`task_id` IN \(([\d,]+)\)", s)
                if ins and str(r["task_id"]) not in ins[0].split(","):
                    continue
                if ids and str(r["task_id"]) not in ids and not any(
                        str(r["task"]).upper().endswith(f"-{i}") for i in ids):
                    continue
                words = re.findall(r"LIKE '%([a-z0-9]+)%'", s)
                if words and not ins:
                    hay = f"{r['task']} {r.get('details') or ''} {r.get('remark') or ''} {r['project']}".lower()
                    if not all(w.lower() in hay for w in words):
                        continue
                    if "LOWER(COALESCE(`status`" in s and (str(r["status"]).lower() in m.TERMINAL or not r["live"]):
                        continue
                out.append(dict(r))
            return out
        return []


def run(world, sc, name, args, **patches):
    db = FakeDB({"": world})
    with patch_all(db) as sent, mock.patch.object(m, "_columns", lambda: COLS):
        m._defs_cache.update(at=0.0, rows=[])
        out = m.run(sc, PHONE, name, args, new_state())
    return out, db, sent


class FinderByIdTest(unittest.TestCase):
    def test_tools_registered_with_prefix(self):
        with patch_all(FakeDB()):
            names = {t["name"] for t in features.tools_for(ME)}
        self.assertTrue({"finder_by_id", "finder_search", "finder_explain_doer", "finder_prepare_cancel"} <= names)
        self.assertTrue(all(t["name"].startswith("finder_") for t in m.TOOLS))

    def test_extra_schemas_are_searched(self):
        with mock.patch.object(tasks, "_fms_columns", lambda: {"help_slip": {"task_id"}}), \
                mock.patch.object(m, "_extra_columns", lambda: {"new_labour_creation_fms": {"task_id"}}):
            self.assertEqual(set(m._columns()), {"help_slip", "new_labour_creation_fms"})

    def test_labour_hint_ranks_labour_creation_first(self):
        w = World([T("new_labour_creation_fms", 190, "Technical Services - Mall", status="Completed", stage="Done"),
                   T("new_material_creation_fms", 190, "Some Raiser"),
                   T("sales_planned_site_visit_fms", 190, "Visit")])
        out, db, _ = run(w, ME, "finder_by_id", {"id": "190", "hint": "labour creation task id status"})
        self.assertEqual(len(out["best"]), 1)
        self.assertEqual(out["best"][0]["db"], "new_labour_creation_fms")
        self.assertEqual(out["best"][0]["fms"], "FMS - NEW LABOUR CREATION")
        self.assertEqual({x["db"] for x in out["other_matches"]},
                         {"new_material_creation_fms", "sales_planned_site_visit_fms"})
        union = next(q for q in db.queries if "UNION ALL" in q or "`new_labour_creation_fms`.`tasks`" in q)
        self.assertIn("`task_id` = 190", union)
        self.assertFalse(any("REPLACE(" in q for q in db.queries))

    def test_esti_label_beats_task_id(self):
        w = World([T("fms_boq_estimation_26", 597, "5W Wall Surface Brick Light", fms="FMS - PREPARATION OF BOQ"),
                   T("fms_boq_estimation_26", 601, "ESTI-597", fms="FMS - ESTIMATION", status="Completed",
                     stage="RB"),
                   T("help_slip", 597, "Help")])
        out, _, _ = run(w, ME, "finder_by_id", {"id": "Esti 597"})
        self.assertEqual([c["task_id"] for c in out["best"]], ["601"])
        self.assertEqual(out["best"][0]["fms"], "FMS - ESTIMATION")
        self.assertNotIn(597, [x["task_id"] for x in out["other_matches"]])

    def test_wo_all_project_and_triveni_cam_aliases(self):
        w = World([T("fms_amendment_requisition_all_project", 362, "Civil Structure Work", stage="P13"),
                   T("help_slip", 362, "Help"), T("sales_planned_site_visit_fms", 362, "Visit")])
        out, _, _ = run(w, ME, "finder_by_id", {"id": "362", "hint": "work order status all project"})
        self.assertEqual(out["best"][0]["db"], "fms_amendment_requisition_all_project")
        w = World([T("fms_triveni_cam_petty_cash", 13, "PETTY CASH TRIVENI CAM", project="NEW KOLKATA TRIVENI - CAM"),
                   T("new_material_creation_triveni_fms", 13, "Santanu", live=0, status="Cancelled"),
                   T("fms_ba_triveni_mall", 13, "BA", project="NEW KOLKATA - TRIVENI MALL"),
                   T("help_slip", 13, "Help")])
        out, _, _ = run(w, ME, "finder_by_id", {"id": "13", "hint": "Triveni cam task id"})
        self.assertEqual([c["db"] for c in out["best"]],
                         ["fms_triveni_cam_petty_cash", "new_material_creation_triveni_fms"])  # open one first

    def test_person_name_in_task_name(self):
        w = World([T("new_material_creation_fms", 602, "Anurudha Mondal"), T("help_slip", 602, "Help"),
                   T("sales_planned_site_visit_fms", 602, "Visit")])
        out, _, _ = run(w, ME, "finder_by_id", {"id": "Anurudha mondal 602", "hint": "task kon fms"})
        self.assertEqual(out["best"][0]["db"], "new_material_creation_fms")

    def test_ambiguous_number_asks(self):
        w = World([T(db, 13, "x") for db in ("help_slip", "fms_ba_triveni_mall", "new_task_creation_fms",
                                             "sales_planned_site_visit_fms", "new_material_creation_fms")])
        out, _, _ = run(w, ME, "finder_by_id", {"id": "13"})
        self.assertEqual(out["best"], [])
        self.assertEqual(len(out["other_matches"]), 5)
        self.assertIn("ask which one", out["note"])

    def test_ticket_by_st_label(self):
        w = World(tickets=[{"id": 12, "raiser_emp_code": "AR000600", "solver_emp_code": "AR000500",
                            "task_name": "Fix pump", "status": "Pending", "complete_date": "2026-12-30 18:00:00"}])
        out, db, _ = run(w, ME, "finder_by_id", {"id": "ST-12"})
        self.assertEqual(out["best"][0]["task_id"], "ST-12")
        self.assertFalse(any("`.`tasks`" in q for q in db.queries))      # no FMS scan for an ST- id

    def test_refusals(self):
        with self.assertRaises(tasks.ScopeError):
            run(World(), ME, "finder_by_id", {"id": "x" * 70})
        with self.assertRaises(tasks.ScopeError):
            run(World(), ME, "finder_by_id", {"id": "abc"})
        with self.assertRaises(tasks.ScopeError):
            run(World(), ME, "finder_by_id", {"id": "5", "db": "x`; DROP"})


class CancelInfoTest(unittest.TestCase):
    HIST = {"fms_amendment_requisition_all_project": [
        {"from_stage": "P6", "to_stage": "Cancelled", "decision": "Cancelled", "actual_time": "2026-12-08 09:54:08",
         "remark": "Cancelled as per mail from Sanjib Roy", "submit_emp_id": "admin"},
        {"from_stage": "P5", "to_stage": "P6", "decision": "Yes", "actual_time": "2026-12-07 17:52:17",
         "remark": "OK", "submit_emp_id": "AR000500"}]}

    def world(self, **k):
        return World([T("fms_amendment_requisition_all_project", 387, "DG Registration", stage="P6", live=0,
                        status="Cancelled")], hist=self.HIST, **k)

    def test_who_cancelled_from_history_summary_only(self):
        out, _, _ = run(self.world(), ME, "finder_by_id", {"id": "387", "hint": "new wo amendment requisition"})
        card = out["best"][0]
        self.assertEqual(card["status"], "Cancelled")
        self.assertIn("'admin' login", card["cancelled"]["by"])
        self.assertEqual(card["cancelled"]["at"], "08 Dec 2026 09:54")
        self.assertNotIn("reason", card["cancelled"])          # not involved: no remark
        self.assertNotIn("history", card)
        self.assertIn("Summary only", card["details"])

    def test_involved_sees_reason_and_history(self):
        out, _, _ = run(self.world(), scope("AR000600"), "finder_by_id", {"id": "387", "hint": "wo"})
        card = out["best"][0]
        self.assertIn("Sanjib Roy", card["cancelled"]["reason"])
        self.assertEqual(card["history"][1]["by"], "Doer Person")
        self.assertEqual(card["raised_by"], "Raiser Person")

    def test_hod_of_doer_is_involved(self):
        out, _, _ = run(self.world(), scope("AR000700"), "finder_by_id", {"id": "387", "hint": "wo"})
        self.assertIn("history", out["best"][0])

    def test_cancellation_log_preferred(self):
        w = self.world(cancels=[{"source_db": "fms_amendment_requisition_all_project", "task_id": "387",
                                 "cancelled_by": "AR000080", "cancelled_by_emp_code": "AR000080",
                                 "cancelled_at": "2026-12-08 11:02:48", "remark": "Need To Cancel",
                                 "prev_stage": "P1"}])
        out, _, _ = run(w, ME, "finder_by_id", {"id": "387", "hint": "wo"})
        self.assertEqual(out["best"][0]["cancelled"]["by"], "Canceller Person")
        self.assertEqual(out["best"][0]["cancelled"]["source"], "cancellation log")


class SearchTest(unittest.TestCase):
    def test_open_work_by_words_and_project(self):
        w = World([T("new_task_creation_fms", 50, "Energy meter installation", project="NEW KOLKATA - TRIVENI",
                     stage="P5", since="2026-11-20 10:00:00"),
                   T("new_task_creation_fms", 51, "Energy meter installation", project="NEW KOLKATA - TRIVENI",
                     status="Completed")],
                  tickets=[{"id": 9, "task_name": "energy meter installation papers", "status": "Pending",
                            "doer": "AR000500", "since": "2026-12-09 10:00:00", "planned": "2026-12-01 18:00:00"}])
        out, db, _ = run(w, ME, "finder_search", {"text": "Energy meter installation work where stuck",
                                                  "project": "Triveni"})
        self.assertEqual(out["searched_for"], ["energy", "meter", "installation"])
        self.assertEqual([x["task_id"] for x in out["open_work"]], [50, "ST-9"])      # longest waiting first
        self.assertEqual(out["open_work"][0]["with"], "Doer Person")
        self.assertEqual(out["open_work"][0]["stuck_at"], "P5")
        self.assertIn("overdue_by", out["open_work"][1])
        fms_sql = next(q for q in db.queries if "`new_task_creation_fms`.`tasks`" in q)
        self.assertIn("LIKE '%energy%'", fms_sql)
        self.assertIn("LIKE '%Triveni%'", fms_sql)
        self.assertFalse(any("REPLACE(" in q for q in db.queries))

    def test_retry_with_fewer_words(self):
        w = World([T("new_task_creation_fms", 50, "Energy meter fitting")])
        out, _, _ = run(w, ME, "finder_search", {"text": "energy meter installation"})
        self.assertEqual(out["found"], 1)
        self.assertIn("Nothing matched all of", out["note"])

    def test_needs_words(self):
        with self.assertRaises(tasks.ScopeError):
            run(World(), ME, "finder_search", {"text": "where is it stuck"})


class ExplainTest(unittest.TestCase):
    STEP = [{"step_code": "P2", "title": "Approve", "doer_rule": "fixed", "doer_ref": "",
             "primary_emp_code": "AR000999", "secondary_emp_codes": ""}]
    PD = [{"project_name": "NEW KOLKATA - SANGAM", "primary_emp_code": "AR000500", "secondary_emp_codes": "AR000800",
           "doer_source": "person", "doer_ref": None}]

    def test_project_row_and_hod_person(self):
        w = World([T("new_task_creation_fms", 587, "PHE Theft")], steps=self.STEP, pds=self.PD)
        out, _, _ = run(w, ME, "finder_explain_doer", {"id": "587", "hint": "new task creation",
                                                         "person": "AR000700"})
        self.assertEqual(out["doer_rule"]["rule"], "fixed")
        self.assertIn("Project 'NEW KOLKATA - SANGAM' has its own row", out["doer_rule"]["project_row"])
        self.assertIn("Doer Person", out["doer_rule"]["project_row"])
        self.assertEqual(out["current_doer"], "Doer Person")
        self.assertIn("HOD of the doer", out["person"]["why_they_see_it"][0])
        self.assertNotIn("note", out)

    def test_reassigned_and_not_involved(self):
        w = World([T("new_task_creation_fms", 587, "PHE Theft")], steps=self.STEP)
        out, _, _ = run(w, ME, "finder_explain_doer", {"id": "587", "person": "AR001234"})
        self.assertIn("reassigned", out["note"])
        self.assertIn("None of the portal's rules", out["person"]["why_they_see_it"][0])

    def test_map_rule(self):
        step = [{**self.STEP[0], "doer_rule": "map", "doer_ref": "proposer"}]
        w = World([T("new_task_creation_fms", 587, "PHE Theft")], steps=step,
                  tc={"doer_maps": {"proposer": {"table": "new_task_creation_fms.proposer_doer_map",
                                                 "code": "proposer", "match": {"project": "project",
                                                                               "department": "department"}}}})
        out, _, _ = run(w, ME, "finder_explain_doer", {"id": "587"})
        self.assertIn("new_task_creation_fms.proposer_doer_map", out["doer_rule"]["in_words"])
        self.assertIn("department, project", out["doer_rule"]["in_words"])

    def test_ambiguous_refused(self):
        w = World([T("help_slip", 5, "a"), T("new_task_creation_fms", 5, "b")])
        with self.assertRaises(tasks.ScopeError):
            run(w, ME, "finder_explain_doer", {"id": "5"})


class CancelTest(unittest.TestCase):
    def world(self, **k):
        return World([T("new_task_creation_fms", 587, "PHE Theft", stage="P1")], **k)

    def test_non_admin_gets_ticket_to_desk(self):
        got = {}

        def fake_ticket(scope, phone, solver, task_name, due):
            got.update(solver=solver, task=task_name, due=due)
            return {"status": "awaiting_confirmation"}
        with mock.patch.object(actions, "prepare_ticket", fake_ticket):
            out, _, _ = run(self.world(), ME, "finder_prepare_cancel",
                            {"id": "587", "hint": "new task creation", "reason": "duplicate"})
        self.assertEqual(got["solver"], "AR001982")
        self.assertIn("Please cancel FMS - NEW TASK CREATION / MODIFICATION #587", got["task"])
        self.assertIn("duplicate", got["task"])
        self.assertIn("why_a_ticket", out)

    def test_admin_needs_proof_file_then_proposes(self):
        w = self.world(access=[{"emp_code": "AR001982", "role": "admin"}])
        with self.assertRaises(tasks.ScopeError):
            run(w, ADMIN, "finder_prepare_cancel", {"id": "587", "reason": "duplicate"})
        with mock.patch.object(actions, "_media", lambda phone: {"name": "mail.pdf", "msg": {}}):
            out, _, sent = run(w, ADMIN, "finder_prepare_cancel",
                               {"id": "587", "reason": "duplicate", "attach_last_file": True})
        self.assertEqual(out["status"], "awaiting_confirmation")
        p = sent["store"]["pending." + PHONE]
        self.assertEqual(p["action"], "feat:work_finder:cancel")
        self.assertEqual(p["params"]["path"], "engine")
        self.assertEqual(p["params"]["fms_key"], "new_task_creation_fms")
        self.assertEqual(p["params"]["stage"], "P1")

    def test_doer_with_cancel_decision_submits_it(self):
        got = {}

        def fake_submit(scope, phone, db, tid, decision, remark, attach_last_file=False):
            got.update(db=db, tid=tid, decision=decision, remark=remark)
            return {"status": "awaiting_confirmation"}
        w = self.world(decs=[{"label": "Cancel"}])
        with mock.patch.object(actions, "prepare_fms_submit", fake_submit):
            run(w, scope("AR000500"), "finder_prepare_cancel", {"id": "587", "reason": "not needed"})
        self.assertEqual(got, {"db": "new_task_creation_fms", "tid": 587, "decision": "Cancel",
                               "remark": "not needed"})

    def test_already_cancelled(self):
        w = World([T("new_task_creation_fms", 587, "PHE Theft", live=0, status="Cancelled")],
                  cancels=[{"source_db": "new_task_creation_fms", "task_id": "587", "cancelled_by": "AR000080",
                            "cancelled_by_emp_code": "AR000080", "cancelled_at": "2026-12-08 11:02:48",
                            "remark": "", "prev_stage": "P1"}])
        with self.assertRaisesRegex(tasks.ScopeError, "already Cancelled .by Canceller Person"):
            run(w, ME, "finder_prepare_cancel", {"id": "587", "reason": "dup"})

    def test_reason_required(self):
        with self.assertRaises(tasks.ScopeError):
            run(self.world(), ME, "finder_prepare_cancel", {"id": "587", "reason": ""})


class ExecCancelTest(unittest.TestCase):
    P = {"db": "help_slip", "task_id": 5, "reason": "dup", "fms_key": None, "stage": "P2", "path": "legacy"}

    def go(self, params, actor, routes):
        db = FakeDB(routes)
        with patch_all(db), mock.patch.object(m, "_columns", lambda: COLS), \
                mock.patch.object(actions, "_upload_media", lambda phone, key: "fms_uploads/x/proof.pdf"):
            return m._exec_cancel(params, actor, PHONE), db

    def test_legacy_cancel_mirrors_portal(self):
        out, db = self.go(self.P, "AR001982", {"FOR UPDATE": [{"task_id": 5, "status": "Pending", "stage": "P2"}]})
        self.assertIn("Cancelled #5", out)
        sqls = [w[0] for w in db.writes]
        self.assertIn("FOR UPDATE", sqls[0])
        self.assertTrue(sqls[1].startswith("UPDATE `help_slip`.`tasks` SET is_view = 0, status = 'Cancelled'"))
        self.assertIn("INSERT INTO alcovedb_2024.fms_task_cancellations", sqls[2])
        self.assertEqual(db.writes[2][1], ("help_slip", "5", "Pending", "P2", "fms_uploads/x/proof.pdf", "dup",
                                           "AR001982", "AR001982"))

    def test_legacy_refuses_others_and_moved_tasks(self):
        with self.assertRaises(writes.WriteError):
            self.go(self.P, "AR000143", {"FOR UPDATE": [{"task_id": 5, "status": "Pending", "stage": "P2"}]})
        with self.assertRaisesRegex(writes.WriteError, "moved on"):
            self.go(self.P, "AR001982", {"FOR UPDATE": [{"task_id": 5, "status": "Pending", "stage": "P3"}]})
        with self.assertRaisesRegex(writes.WriteError, "already cancelled"):
            self.go(self.P, "AR001982", {"FOR UPDATE": []})

    def test_engine_cancel_runs_fms_cancel(self):
        import contextlib
        calls = []

        class E:
            class FmsError(Exception):
                pass

            def fms_cancel(self, key, tid, remark, att, emp):
                calls.append((key, tid, remark, att, emp))
                return True

        @contextlib.contextmanager
        def ctx(code=""):
            yield E()
        p = {**self.P, "db": "new_task_creation_fms", "fms_key": "new_task_creation_fms", "path": "engine"}
        with mock.patch.object(writes, "engine_ctx", ctx):
            out, db = self.go(p, "AR000367", {"fms_access": [{"emp_code": "AR000367"}],
                                              "FOR UPDATE": [{"task_id": 5, "status": "Pending", "stage": "P2"}]})
        self.assertIn("Cancelled #5", out)
        self.assertEqual(calls, [("new_task_creation_fms", 5, "dup", "fms_uploads/x/proof.pdf", "AR000367")])
        self.assertIn("FOR UPDATE", db.writes[1][0])

    def test_engine_rechecks_admin(self):
        p = {**self.P, "db": "new_task_creation_fms", "fms_key": "new_task_creation_fms", "path": "engine"}
        with self.assertRaisesRegex(writes.WriteError, "not an FMS admin"):
            self.go(p, "AR000143", {"fms_access": []})


if __name__ == "__main__":
    unittest.main()
