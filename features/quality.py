"""
Quality Score (Employee Quality Score dashboard / MIS) on WhatsApp.

Portal references (New Intrasite V2/APP.py):
  /quality_dashboard            :3211  redirects to the MIS
  /quality_dashboard/mis        :3560  one row per employee per QC week (or ?view=all cumulative)
  /quality_dashboard/mis/detail :3635  every checked attempt of ONE employee
  /quality_dashboard/mis/week_tasks :3691  the returned tasks of one employee in one QC week
  /quality_dashboard/mis/commit :3740  commitment for the FOLLOWING QC week (upsert)
  visibility _quality_visible_scope()  :3285  QUALITY_SUPERADMIN :3262 sees all; anyone
             else: self + HOD_ID = me OR Reporting_DOER_id = me, + (director / EA)
             the director's codes and everyone whose Reporting_DOER_id is one of them
  rows       _quality_all_rows() :3410 over QUALITY_FMS_CONFIG :2105 via
             _fms_quality_rows() :2915, Designer/Engine FMS folded in by
             _quality_fold_engine_fms() :2600; only ACTIVE employees (:2773)
  score      _score_from() :2842  -(returns / max(total, returns)) %, 1 dp
  QC week    _qc_week() :2879  week 1 = 1 Apr to the first Sunday, then Mon-Sun

The commitment is offered as a confirmed action: one fixed upsert on
alcovedb_2024.quality_commitments, gated by the same visible scope.
"""

import re
from datetime import date, datetime, timedelta

import features
import tasks

NAME = "quality"
PROMPT = ("- Quality Score: quality_my_score (own QC week: checked tasks, returns, QWND %, returned tasks); "
          "quality_team_mis (HOD / director: team's Quality MIS, same visibility as the portal); "
          "prepare_quality_commitment saves a commitment for the following QC week (YES needed).")

# APP.py:3262 QUALITY_SUPERADMIN (also the EM Report's all-data list)
QUALITY_SUPERADMIN = {"AR000623", "AR000367", "AR000773", "AR002252", "AR002251", "AR000979"}
_COLL = "COLLATE utf8mb4_general_ci"

# ─── QUALITY_FMS_CONFIG, copied verbatim from APP.py:2105-2643 ───
QUALITY_FMS_CONFIG = {
    # ── FMS migrated off the legacy fms_p1..pN tables ───────────────
    #    These used to be scored from each legacy schema's `all_fms` audit
    #    log. Those schemas were dropped after migration, so each is now
    #    scored from its own task_updates with the self_join rule: every
    #    Yes/No at a checker stage is attributed to whoever submitted the
    #    task INTO that stage. Checker stages are the ones where a 'No'
    #    really sends the task back (confirmed in the data on 25-Sep-2026);
    #    backward_only ignores 'No' answers that leave a task in place.
    #    Keys are the menu labels, so each lands on its own card.
    #    Not listed: Labour Material Modification Merge and HR Joining - no
    #    returns are recorded in their task_updates yet (not yet tracked).
    #    (HR Joining runs on the FMS Engine since 02-Nov-2026: it has no
    #    'No' decision - Revision reschedules in place - so still nothing
    #    to score. Labour / Material Modification Merge runs on the FMS
    #    Engine since 02-Nov-2026 with quality_on 0 - still not scored; its
    #    P2..P8 history is in ..._db2, new rows in ..._db1.)
    # Runs on the FMS Engine (new_task_creation_fms) since 02-Nov-2026: the
    # engine writes the same task_updates (from_stage / to_stage / decision /
    # submit_emp_id), so P3 'No' still blames whoever submitted the task
    # INTO P3 (the P2 Proposer); fms_step.quality_blame_step of P3 = P2.
    "FMS - NEW TASK CREATION / MODIFICATION": {
        "db": "new_task_creation_fms",
        "self_join": [
            {"stages": ["P3"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P3 – Data incorrect (P2 doer)"},
        ],
    },
    "FMS - NEW MATERIAL CREATION": {
        "db": "new_material_creation_fms",
        "self_join": [
            {"stages": ["P2"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P2 – Category wrong (P1 doer)"},
            {"stages": ["P3"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P3 – Detail wrong (P2 doer)"},
            {"stages": ["P4"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P4 – Report wrong (P3 doer)"},
        ],
    },
    "FMS - NEW LABOUR CREATION": {
        "db": "new_labour_creation_fms",
        "self_join": [
            {"stages": ["P2"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P2 – Category wrong (P1 doer)"},
            {"stages": ["P3"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P3 – Detail wrong (P2 doer)"},
            {"stages": ["P4"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P4 – Report wrong (P3 doer)"},
        ],
    },
    # Runs on the FMS Engine (assets_liability_fms). The checker step is P4
    # ("Is the A/L statement correct?"): its 'No' sends the statement back to
    # P3, blaming whoever submitted the task INTO P4 (the P3 doer) - the same
    # submit_emp_id on the old code's rows and the engine's. The engine has
    # no P2 'No' (the code had none either); the P2 spec still scores the
    # P1 doer on the rows of the earlier code version that had one.
    "FMS - PREPARATION OF ASSETS LIABILITY STATEMENT": {
        "db": "assets_liability_fms",
        "self_join": [
            {"stages": ["P2"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P2 – Returned to P1 doer"},
            {"stages": ["P4"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P4 – Statement not correct (P3 doer)"},
        ],
    },
    # Runs on the FMS Engine (new_vendor_registration_fms) since 02-Nov-2026:
    # the engine writes the same task_updates (from_stage / to_stage /
    # decision / submit_id), so a P5 / P6 'No' still blames whoever submitted
    # the task INTO that step (the P4 doer); fms_step.quality_blame_step = P4.
    "FMS - NEW VENDOR REGISTRATION": {
        "db": "fms_new_vendor_registration_2026",
        "self_join": [
            {"stages": ["P5"], "maker_col": "submit_id", "backward_only": True,
             "step_label": "P5 – Returned to P4 doer"},
            {"stages": ["P6"], "maker_col": "submit_id", "backward_only": True,
             "step_label": "P6 – Returned to P4 doer"},
        ],
    },
    # Runs on the FMS Engine (new_contractor_registration_fms) since
    # 02-Nov-2026: the engine writes the same task_updates columns (from_stage
    # / to_stage / decision / submit_id), so P5 'No' still blames whoever
    # submitted the task INTO P5 (the P4 doer); fms_step.quality_blame_step
    # of P5 = P4.
    "FMS - NEW CONTRACTOR REGISTRATION": {
        "db": "fms_new_contractor_registration_2026",
        "self_join": [
            {"stages": ["P5"], "maker_col": "submit_id", "backward_only": True,
             "step_label": "P5 – Returned to P4 doer"},
        ],
    },
    "FMS - NEW MATERIAL CREATION - NEW KOLKATA TRIVENI - CAM": {
        "db": "new_material_creation_triveni_fms",
        "self_join": [
            {"stages": ["P2"],  "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P2 – Returned to P1 doer"},
            {"stages": ["P3A"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P3A – Returned (P2 doer)"},
            {"stages": ["P3B"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P3B – Returned to P2 doer"},
            {"stages": ["P4B"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P4B – Returned to P3B doer"},
            {"stages": ["P5B"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P5B – Returned to P4B doer"},
        ],
    },

    # ── All Project Petty Cash FMS ──────────────────────────────────
    #    Runs on the FMS Engine (all_project_petty_cash_fms). The only
    #    correction step is P3 ("Is invoice approved?"); its "No" sends the
    #    invoice back to P2, blaming the P2 doer (Admin Asst who made the
    #    entry): whoever submitted the task INTO P3 (self_join on
    #    submit_id), the same person on the old code's rows and the engine's.
    "FMS - PETTY CASH RE FURNISHING": {
        "db": "fms_petty_cash_2026",
        "self_join": [
            {"stages": ["P3"], "maker_col": "submit_id", "backward_only": True,
             "step_label": "P3 – Invoice not approved (P2 doer)"},
        ],
    },

    # ── Documents Handed Over ───────────────────────────────────────
    #    Runs on the FMS Engine (documents_handed_over). P2 ("give
    #    acceptance") 'No' returns the document to the submitter at P1; the
    #    wrongdoer is whoever submitted the task INTO P2 (self_join on
    #    task_updates.submit_id: the raiser on the engine's START -> P2 row,
    #    the resubmitter on P1 -> P2). The old code answered ACCEPT / RETURN
    #    and kept a 'DH-...' reference in submit_id: those rows are not
    #    Yes / No, so they are not scored.
    "FMS - DOCUMENTS HANDED OVER": {
        "db": "dochandover",
        "self_join": [
            {"stages": ["P2"], "maker_col": "submit_id", "backward_only": True,
             "step_label": "P2 – Document returned (submitter)"},
        ],
    },

    # ── FMS for Emergency Work ──────────────────────────────────────
    #    P2 ("Is Director approval attached?") "No" sends the request back
    #    to the raising HOD at P1 - the person who submitted just before,
    #    i.e. previous_id. P5 ("ERP entries correct?") "No" sends it back to
    #    P3; previous_id there is the P4 submitter, the same Sr. Manager IT
    #    who made the ERP entry. Runs on the FMS Engine (ultra_emergency_work)
    #    since 02-Nov-2026: the engine writes previous_id (= the task's last
    #    submitter) on every task_updates row, so the same queries score the
    #    old rows and the engine's.
    "FMS - ULTRA EMERGENCY WORK": {
        "db": "fms_emergency_work",
        "reject_queries": [
            {"table": "task_updates", "decision_col": "decision",
             "where": "from_stage='P2' AND decision='No'",
             "blame_col": "previous_id", "date_col": "actual_time",
             "step_label": "P2 – Director approval missing (P1 raiser)"},
            {"table": "task_updates", "decision_col": "decision",
             "where": "from_stage='P5' AND decision='No'",
             "blame_col": "previous_id", "date_col": "actual_time",
             "step_label": "P5 – ERP entry incorrect (P3 doer)"},
        ],
    },

    # ── Triveni Cam Petty Cash FMS ──────────────────────────────────
    #    Runs on the FMS Engine (petty_cash_triveni_cam). A 'No' at P2
    #    (expense not approved) sends the request back to P1, a 'No' at P4
    #    (invoice not approved) back to P3; the wrongdoer is whoever
    #    submitted the task INTO the checker step (self_join on
    #    submit_emp_id). The old rule read actual_emp_id of the 'No' row,
    #    which the engine fills with the doer of the step LEFT (the checker),
    #    so it would blame the checker on engine rows. Old rows: the old
    #    raise wrote no task_updates row, so a P2 answer on a task's first
    #    pass has no maker row and is not counted (11 Yes + 1 test No before
    #    02-Nov-2026); engine raises write START -> P2 as the raiser.
    "FMS - PETTY CASH RE FURNISHING - NEW KOLKATA TRIVENI CAM": {
        "db": "fms_triveni_cam_petty_cash",
        "self_join": [
            {"stages": ["P2"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P2 – Expense not approved (P1 doer)"},
            {"stages": ["P4"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P4 – Invoice not approved (P3 doer)"},
        ],
    },

    # ── Budget Actual Sangam FMS ────────────────────────────────────
    #    Runs on the FMS Engine (ba_sangam): ONE schema fms_ba_sangam holds the
    #    month task (P3..P8), its seven stream children (project A..G, P1x/P2)
    #    and P6A / P9 / P10; the old fms_con_sangam*_bas rows were copied in
    #    with their task_updates (17_ba_sangam_migrate.sql). Correction steps:
    #      P2 (per-stream check) → blame the P1 doer of that stream A–G
    #         (task_updates.project = the stream letter, old rows and new).
    #      P4 → blame P3 doer;  P7 → blame P6 doer (previous preparer).
    #    P3 & P6 are the same person here, so P4/P7 use a fixed blame.
    #    F: AR000471 (INACTIVE) handed P1F to the placeholder AR000220 in the
    #    engine definition - same code here (owner to name the real doer).
    "Budget Actual Sangam FMS": {
        "db": "fms_ba_sangam",
        "reject_queries": [
            {"db": "fms_ba_sangam", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P2' AND decision='No'", "group_col": "project",
             "blame_map": {"A": "AR000209", "B": "AR000045", "C": "AR000212",
                           "D": "AR000356", "E": "AR000835", "F": "AR000220", "G": "AR000062"},
             "step_label": "P2 – Report wrong (P1 project doer)"},
            {"db": "fms_ba_sangam", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P4' AND decision='No'", "fixed_blame": "AR000209",
             "step_label": "P4 – Report wrong (P3 doer)"},
            {"db": "fms_ba_sangam", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P7' AND decision='No'", "fixed_blame": "AR000209",
             "step_label": "P7 – Report wrong (P6 doer)"},
        ],
    },

    # ── Budget Actual Triveni FMS ───────────────────────────────────
    #    Runs on the FMS Engine (ba_triveni): ONE schema fms_ba_triveni holds
    #    the month task (P3..P8), its seven stream children (project A..G,
    #    P1x/P2) and P6A / P9 / P10; the old fms_con_triveni*_bat rows were
    #    copied in with their task_updates (17_ba_triveni_migrate.sql).
    #    P2 (per-stream check) → blame the P1 doer of that stream A–G
    #    (task_updates.project = the stream letter, old rows and new);
    #    P4 → P3 doer, P7 → P6 doer (both Rahul Das, AR001732).
    #    F: AR002130 (INACTIVE) handed P1F to AR001636 in the engine
    #    definition (owner default) - same code here.
    "Budget Actual Triveni FMS": {
        "db": "fms_ba_triveni",
        "reject_queries": [
            {"db": "fms_ba_triveni", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P2' AND decision='No'", "group_col": "project",
             "blame_map": {"A": "AR001732", "B": "AR000212", "C": "AR000212",
                           "D": "AR000356", "E": "AR000835", "F": "AR001636", "G": "AR000062"},
             "step_label": "P2 – Report wrong (P1 project doer)"},
            {"db": "fms_ba_triveni", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P4' AND decision='No'", "fixed_blame": "AR001732",
             "step_label": "P4 – Report wrong (P3 doer)"},
            {"db": "fms_ba_triveni", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P7' AND decision='No'", "fixed_blame": "AR001732",
             "step_label": "P7 – Report wrong (P6 doer)"},
        ],
    },

    # ── Budget Actual Duets FMS ─────────────────────────────────────
    #    Runs on the FMS Engine (ba_duets): ONE schema fms_ba_duets holds the
    #    month task (P3A track), stream A, the P3B track, the stream children
    #    (project B..H), P6 / P6A and P9 / P10; the old fms_con_duets*_bad rows
    #    were copied in with their task_updates (17_ba_duets_migrate.sql).
    #    A/B-split flow. Correction steps P2 / P4A / P4B / P7:
    #      P2 (checks P1 C–H) → blame that project's P1 doer
    #         (task_updates.project = the stream letter, old rows and new).
    #      P4A → P3A doer (Suman Kotal);  P4B → P3B doer (Rahul Das).
    #      P7  → P6 doer (Suman Kotal).
    "Budget Actual Duets FMS": {
        "db": "fms_ba_duets",
        "reject_queries": [
            {"db": "fms_ba_duets", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P2' AND decision='No'", "group_col": "project",
             "blame_map": {"C": "AR001659", "D": "AR001659", "E": "AR000356",
                           "F": "AR001659", "G": "AR001659", "H": "AR000062"},
             "step_label": "P2 – Report wrong (P1 project doer)"},
            {"db": "fms_ba_duets", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P4A' AND decision='No'", "fixed_blame": "AR000209",
             "step_label": "P4A – Report wrong (P3A doer)"},
            {"db": "fms_ba_duets", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P4B' AND decision='No'", "fixed_blame": "AR001732",
             "step_label": "P4B – Report wrong (P3B doer)"},
            {"db": "fms_ba_duets", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P7' AND decision='No'", "fixed_blame": "AR000209",
             "step_label": "P7 – Report wrong (P6 doer)"},
        ],
    },

    # ── Budget Actual Triveni Mall FMS ──────────────────────────────
    #    Runs on the FMS Engine (ba_triveni_mall): ONE schema
    #    fms_ba_triveni_mall holds the month task (P3..P6) and its six stream
    #    children (project A..F, P1x / own check P2x); the old fms_triveni_task /
    #    fms_triveni_main rows were copied in with their task_updates (stream
    #    rows whose task was deleted at the source keep project, task_id NULL)
    #    by 17_ba_triveni_mall_migrate.sql. Correction steps:
    #      P2A..P2F (per-stream check) → blame the P1 doer of that stream A–F
    #         (task_updates.project = the stream letter, old rows and new).
    #      P4 → blame P3 doer (Suman Kotal).
    #    Letters follow the monthly job (A CAM/trial, B income, C advertising,
    #    D salary, E units leased, F stock); doers = the engine definition's
    #    owner defaults (B Ashish, E Wrick, F Manoj).
    "Budget Actual Triveni Mall FMS": {
        "db": "fms_ba_triveni_mall",
        "reject_queries": [
            {"db": "fms_ba_triveni_mall", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage IN ('P2A','P2B','P2C','P2D','P2E','P2F') AND decision='No'",
             "group_col": "project",
             "blame_map": {"A": "AR000835", "B": "AR000835", "C": "AR000835",
                           "D": "AR000356", "E": "AR000189", "F": "AR000062"},
             "step_label": "P2 – Report wrong (P1 project doer)"},
            {"db": "fms_ba_triveni_mall", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P4' AND decision='No'", "fixed_blame": "AR000209",
             "step_label": "P4 – Report wrong (P3 doer)"},
        ],
    },

    # ── Budget Actual The Curve FMS ─────────────────────────────────
    #    Runs on the FMS Engine (ba_curve): ONE schema fms_ba_curve holds the
    #    month task (P3A..P7A track), stream A, the P3B..P7B track, the stream
    #    children (project B..H), P8 / P8A and P11 / P12; the old
    #    fms_con_curve*_bad rows were copied in (17_ba_curve_migrate.sql).
    #    A/B-stream flow with re-check loop. Correction diamonds:
    #      P2 (P1 / RP1 C–H)     → that project's P1 doer (task_updates.project).
    #      P4A/P7A → P3A/P6A doer (Suman Kotal);  P4B/P7B → Rahul Das.
    #      P9 (final CTC check)  → P8 doer (Suman Kotal).
    "Budget Actual The Curve FMS": {
        "db": "fms_ba_curve",
        "reject_queries": [
            {"db": "fms_ba_curve", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P2' AND decision='No'", "group_col": "project",
             "blame_map": {"C": "AR001659", "D": "AR001659", "E": "AR000356",
                           "F": "AR001659", "G": "AR001659", "H": "AR000062"},
             "step_label": "P2 – Report wrong (P1 project doer)"},
            {"db": "fms_ba_curve", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P4A' AND decision='No'", "fixed_blame": "AR000209",
             "step_label": "P4A – Report wrong (P3A doer)"},
            {"db": "fms_ba_curve", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P4B' AND decision='No'", "fixed_blame": "AR001732",
             "step_label": "P4B – Report wrong (P3B doer)"},
            {"db": "fms_ba_curve", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P7A' AND decision='No'", "fixed_blame": "AR000209",
             "step_label": "P7A – Report wrong (P6A doer)"},
            {"db": "fms_ba_curve", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P7B' AND decision='No'", "fixed_blame": "AR001732",
             "step_label": "P7B – Report wrong (P6B doer)"},
            {"db": "fms_ba_curve", "table": "task_updates", "date_col": "actual_time",
             "where": "from_stage='P9' AND decision='No'", "fixed_blame": "AR000209",
             "step_label": "P9 – CTC report wrong (P8 doer)"},
        ],
    },

    # ── WO New/Amendment Requisition — Triveni CAM ──────────────────
    #    Runs on the FMS Engine (wo_new_amendment_requisition_triveni_cam).
    #    A 'No' at P2/P4/P9/P10/P11 bounces the WO back a stage; the
    #    wrongdoer is whoever submitted the task INTO the checker step
    #    (self_join on submit_emp_id). The old rule read actual_emp_id of the
    #    'No' row, which the engine fills with the doer of the step LEFT
    #    (the checker), so it would blame the checker on engine rows.
    "FMS - NEW WO / AMENDMENT REQUISITION - NEW KOLKATA TRIVENI CAM": {
        "db": "fms_amendment_requisition_new_kolkata",
        "self_join": [
            {"stages": ["P2"],  "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P2 – Request wrong (P1 doer)"},
            {"stages": ["P4"],  "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P4 – Labour req wrong (P3 doer)"},
            {"stages": ["P9"],  "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P9 – Work order wrong (P8 doer)"},
            {"stages": ["P10"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P10 – Returned to P9 doer"},
            {"stages": ["P11"], "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "P11 – Returned to P10 doer"},
        ],
    },

    # ── WO New/Amendment Requisition — All Project ──────────────────
    #    Runs on the FMS Engine (wo_new_amendment_requisition_all_project),
    #    whose task_updates.actual_emp_id is the doer of the step LEFT (the
    #    checker), so the wrongdoer is found by self-join: whoever submitted
    #    the task INTO the checker step. Correction steps of the 14-step flow
    #    are P5/P7/P12/P13/P14; P4/P9/P10/P11 had a 'No' only in the old
    #    11-step flow (history). P2/P3 'No' (MS not required / not in G
    #    sheet) is a branch to P6, not a correction, so it is not counted.
    "FMS - NEW WO / AMENDMENT REQUISITION - ALL PROJECT": {
        "db": "fms_amendment_requisition_all_project",
        "self_join": [
            {"stages": ["P4", "P5", "P7", "P9", "P10", "P11", "P12", "P13", "P14"],
             "maker_col": "submit_emp_id", "backward_only": True,
             "step_label": "Correction – returned to previous doer"},
        ],
    },

    # ── BOQ / Estimation FMS (shared DB fms_boq_estimation_26) ──────
    #    On the FMS Engine since 02-Nov-2026: four definitions (fms_boq,
    #    fms_estimation, fms_boq_it, fms_boq_triveni_cam) on one tasks /
    #    task_updates set, split by stage. The engine writes the same
    #    from_stage / to_stage / decision / submit_id rows, so these self-joins
    #    read engine rows as the old ones; a hand-off makes the Estimation part
    #    a task of its own whose created_emp_code is the BOQ raiser (hand-off
    #    __raiser "raiser"), so the raiser-blame below still holds.
    #    (was: 3 dashboards over one tasks/task_updates set, split by stage.)
    #    task_updates stores no doer id — only submit_id (the actor). For a
    #    "No" at checker stage S, the wrongdoer is the maker who submitted
    #    INTO S: the submit_id of the latest earlier row whose to_stage=S.
    #    That self-join is generic and survives the dynamic doers. Only true
    #    correction diamonds are counted (branch-only 'No's like BP2's
    #    "GFC available?" are excluded).
    #  (Self-join attribution: the wrongdoer is the maker who submitted INTO
    #   the checker stage — see _fms_quality_rows. `self_join` replaces the old
    #   hand-written custom_sql so row-level detail + weekly grouping fall out.)
    "FMS - PREPARATION OF BOQ": {
        "db": "fms_boq_estimation_26",
        "self_join": {"table": "task_updates", "stages": ["BP6"],
                      "step_label": "BOQ not approved (BOQ maker)"},
    },
    "FMS - Preparation Of BOQ for IT / New Kolkata Triveni - CAM": {
        "db": "fms_boq_estimation_26",
        "self_join": {"table": "task_updates", "stages": ["TMP2", "ITP2", "ITP2(M)", "ITP2M"],
                      "step_label": "Requirement/BOQ wrong (maker)"},
    },
    "FMS - ESTIMATION": {
        "db": "fms_boq_estimation_26",
        # P2 / P4 / P7 / P12 / A1 are the five "is the BOQ / requirement
        # correct?" diamonds, and every "No" at them routes back to BP1 or
        # ITP1 — both of which are the RAISER's own step (emp_code
        # 'created_emp_code'). So the decision at these five scores the task
        # raiser (tasks.created_emp_code): 'No' is a return against them,
        # 'Yes' a clean attempt in their favour.
        # The previous-doer self-join is wrong here because the immediate
        # predecessor is only whoever resubmitted — the P2 checker at P4, the
        # P6/P11 estimator at P7/P12 — not the person whose work is judged.
        # (This supersedes the earlier P12-only override onto
        #  qs_maker_emp_code; the raiser, not the QS maker, now carries all
        #  five.) Every other tracked step keeps the previous-doer self-join.
        "self_join": [
            {"table": "task_updates",
             "stages": ["P10", "P14", "A3"],
             "step_label": "Estimation/BOQ wrong (previous doer)"},
            {"table": "task_updates",
             "stages": ["P2", "P4", "P7", "P12", "A1"],
             "step_label": "BOQ/requirement wrong (task raiser)",
             "blame_col": "created_emp_code"},
        ],
    },

    # ── Budget New / Modification & Release FMS ─────────────────────
    #    Single tasks + task_updates log (fms_budget_new). A decision='No'
    #    bounces the budget back a stage and blames the doer it returns to
    #    (P2 No -> the raiser at P1, P3 No -> the P2 doer). Runs on the FMS
    #    Engine (budget_new_releases_fms) since 02-Nov-2026: the old code's
    #    rows (fms_name 'BUDGET-NEW-RELEASE') hold that doer in
    #    actual_emp_code, the engine's in allocate_emp_code (its
    #    actual_emp_code is the doer of the step LEFT, i.e. the checker).
    "FMS - BUDGET - NEW / MODIFICATION & RELEASE": {
        "db": "fms_budget_new",
        "reject_queries": [
            {"table": "task_updates", "where": "decision='No' AND fms_name = 'BUDGET-NEW-RELEASE'",
             "blame_col": "actual_emp_code", "date_col": "actual_time",
             "step_label": "Correction – returned to previous doer"},
            {"table": "task_updates", "where": "decision='No' AND fms_name <> 'BUDGET-NEW-RELEASE'",
             "blame_col": "allocate_emp_code", "date_col": "actual_time",
             "step_label": "Correction – returned to previous doer"},
        ],
    },

    # ── Sales Booking Home Loan / Allotment Letter FMS ──────────────
    #    Only P5 ("is allotment letter correct?") is a correction: No → P4,
    #    blaming the P4 doer (letter generator). P3 No is a booking
    #    cancellation and P7 No is a branch — both excluded.
    #    On the FMS Engine since 02-Nov-2026 (sales_booking_home_loan_fms):
    #    its task_updates rows carry the doer of the step LEFT in
    #    actual_emp_id and the doer of the step ENTERED (P4) in
    #    allocate_emp_id; the old code's rows (fms_name 'SALES BOOKING Home
    #    Loan Allotment Letter') had the P4 doer in actual_emp_id.
    "FMS - Sales Booking Home Loan / Allotment Letter": {
        "db": "Sales_Booking_Home_Loan_FMS",
        "reject_queries": [
            {"table": "task_updates",
             "where": "from_stage='P5' AND decision='No' AND fms_name = 'SALES BOOKING Home Loan Allotment Letter'",
             "blame_col": "actual_emp_id", "date_col": "actual_time",
             "step_label": "P5 – Allotment letter wrong (P4 doer)"},
            {"table": "task_updates",
             "where": "from_stage='P5' AND decision='No' AND fms_name <> 'SALES BOOKING Home Loan Allotment Letter'",
             "blame_col": "allocate_emp_id", "date_col": "actual_time",
             "step_label": "P5 – Allotment letter wrong (P4 doer)"},
        ],
    },

    # ══ INDENT-TO-PO-DELIVERY / PURCHASE (shared DB fms_purchase_26) ══
    #  Runs on the FMS Engine (fms_purchase_full_process) since 02-Nov-2026:
    #  the engine writes the same task_updates (from_stage / to_stage /
    #  decision 'Yes'/'No' / submit_id), so these self-joins read engine rows
    #  as they read the old ones; its P5 / P9 'Cancel' is neither Yes nor No.
    #  All five purchase flowcharts run through ONE tasks/task_updates set
    #  (fms_name always 'fms_purchase'); each "FMS" here is a slice of stages.
    #  task_updates has no doer id — only submit_id (the actor of that row).
    #  For a "No" at checker stage S, the wrongdoer is the maker who moved the
    #  task INTO S: the submit_id of the latest earlier row whose to_stage=S
    #  (the same self-join used for BOQ). Only TRUE correction diamonds are
    #  counted; business branches ("rate contract available?", "rate approval
    #  required?", material-reached follow-ups, cancellation/descope choices)
    #  are excluded. PO Cancellation & PO Rectification have NO correction
    #  step (every decision is a branch), so they are intentionally untracked.

    # ── Purchase Full FMS — correction diamonds P5 / P9 ─────────────
    #    P5 "IS CSQ APPROVED?" No → P4B. The CSQ is generated at P4(A) first and
    #    (after a rejection) re-generated at P4(B); each is logged as
    #    P4A→P5 / P4B→P5 with submit_id = that executive. So we blame the most
    #    recent P4A/P4B generator: 1st P5-No → P4(A) doer, 2nd P5-No → P4(B)
    #    doer. `maker_stages` pins that even if a resend omits to_stage='P5'.
    #    P9 "CHECK & APPROVE PO" No → blame the PO-token maker (P7 doer, i.e.
    #    the row that moved the task into P9).
    #    (P2 "rate contract available?" & P6 "rate approval required?" are
    #     forward branches, not corrections — excluded. P5→Canceled has a NULL
    #     decision so cancellations are never counted as returns.)
    "FMS - Po Rectification/Cancellation/Po to Delivery/Material Rate Approval/Purchase": {
        "db": "fms_purchase_26",
        "self_join": [
            {"table": "task_updates", "stages": ["P5"],
             "maker_stages": ["P4A", "P4B"],
             "step_label": "P5 – CSQ not approved (returned to P4A/P4B maker)"},
            {"table": "task_updates", "stages": ["P9"],
             "maker_stages": ["P7"],
             "step_label": "P9 – PO not approved (returned to P7 maker)"},
        ],
    },

    # ── Rate Approval FMS — correction diamond RA1 ──────────────────
    #    RA1 "ARE THE DATA CORRECT?" No → P8 ⇒ blame the P8 doer (who sent
    #    for rate approval). RA2 "IS RATE APPROVED?" is a director rate
    #    negotiation (not a data mistake) → excluded.
    "Rate Approval FMS": {
        "db": "fms_purchase_26",
        "self_join": {"table": "task_updates", "stages": ["RA1"],
                      "step_label": "RA1 – Rate data wrong (P8 doer)"},
    },

    # ── PO To Delivery FMS — correction diamond PD1 ─────────────────
    #    PD1 "IS THE PO CORRECT AS PER VRE?" No → PR1 (rectification)
    #    ⇒ blame whoever prepared/approved the PO (moved task into PD1).
    #    PD2 "delivered as per schedule?" & PD4/PD6 "material reached?" are
    #    vendor-dependent follow-up branches → excluded.
    "PO To Delivery FMS": {
        "db": "fms_purchase_26",
        "self_join": {"table": "task_updates", "stages": ["PD1"],
                      "step_label": "PD1 – PO wrong per VRE (PO doer)"},
    },

    # ══ SUPPORT TICKET — Re-Open = negative quality (blamed on the SOLVER) ══
    #  Every ticket a solver handled is ONE checked attempt (blamed on
    #  support_tickets.solver_emp_code):
    #    • the ticket was RE-OPENED → decision 'No' (the solver's work was
    #      rejected), dated by the LATEST Re-Open event's timestamp.
    #    • never re-opened → decision 'Yes', dated by submitted_date.
    #  A "re-open remark" is recorded in ticket_extension_history as a
    #  status='Re-Open' row; in this DB that row carries no remark text, so the
    #  presence of the Re-Open event IS the reopen-remark signal. One No per
    #  ticket (not per event). Handled row-by-row in _fms_quality_rows.
    "Support Ticket": {
        "db": "alcovedb_2024",
        "support_ticket": True,
    },
}


# ── QC weeks (APP.py:2874-2912) ─────────────────────────────────────────────
def qc_fy_start(d):
    return date(d.year, 4, 1) if d.month >= 4 else date(d.year - 1, 4, 1)


def qc_week(d):
    if d is None:
        return 0, ""
    if isinstance(d, datetime):
        d = d.date()
    fy = qc_fy_start(d)
    n = ((d + timedelta(days=6 - d.weekday())) - (fy + timedelta(days=6 - fy.weekday()))).days // 7 + 1
    return n, f"Week - {n}"


def week_bounds(n, fy_year):
    """(first_day, last_day) of QC week n of the FY starting 1 Apr fy_year."""
    fy = date(fy_year, 4, 1)
    sun = fy + timedelta(days=6 - fy.weekday()) + timedelta(days=7 * (n - 1))
    return max(fy, sun - timedelta(days=6)), sun


def parse_week(week, today=None):
    """'this' | 'last' | 'Week - 36' | 36  ->  (fy_year, week_num)."""
    today = today or tasks.now().date()
    w = str(week or "this").strip().lower()
    if w in ("this", "this_week", "current", ""):
        d = today
    elif w in ("last", "last_week", "previous"):
        d = today - timedelta(days=7)
    else:
        m = re.search(r"\d+", w)
        if not m or not 1 <= int(m.group()) <= 53:
            raise tasks.ScopeError("Give the week as 'this', 'last' or a QC week number (Week - N).")
        return qc_fy_start(today).year, int(m.group())
    return qc_fy_start(d).year, qc_week(d)[0]


def score_from(returns, total):
    """APP.py:2842 _score_from."""
    denom = max(int(total or 0), int(returns or 0))
    if denom <= 0 or not returns:
        return 0.0
    return -round(returns / denom * 100.0, 1)


def _norm_decision(v):
    return "No" if str(v or "").strip().lower().startswith("no") else "Yes"


def _as_date(v):
    d = tasks._d(v) if not isinstance(v, (date, datetime)) else v
    return d.date() if isinstance(d, datetime) else d


# ── visibility (APP.py:3285 _quality_visible_scope) ─────────────────────────
def _director_codes(code):
    import access
    return access.director_codes(code)


def visible_codes(scope, q=None):
    """None = every employee (QUALITY_SUPERADMIN); else the set of codes. `q`
    runs a SELECT (tasks._q, or a cursor wrapper inside a transaction)."""
    q = q or (lambda sql: tasks._q(sql, limit=3000))
    me = str(scope.me.get("emp_code") or "").strip().upper()
    if me in QUALITY_SUPERADMIN:
        return None
    lit = tasks._code(me)
    codes = {me}
    rows = q(f"SELECT emp_code FROM alcovedb_2024.employee_master WHERE UPPER(TRIM(HOD_ID)) {_COLL} = '{lit}' "
             f"OR UPPER(TRIM(Reporting_DOER_id)) {_COLL} = '{lit}'")
    codes |= {str(r.get("emp_code") or "").strip().upper() for r in rows if r.get("emp_code")}
    dirs = _director_codes(me)
    if dirs:
        rows = q(f"SELECT emp_code FROM alcovedb_2024.employee_master "
                 f"WHERE UPPER(TRIM(Reporting_DOER_id)) {_COLL} IN ({tasks._in_list(dirs)})")
        codes |= {str(r.get("emp_code") or "").strip().upper() for r in rows if r.get("emp_code")}
        codes |= set(dirs)
    return codes


def _team_ok(scope):
    me = str(scope.me.get("emp_code") or "").upper()
    return bool(me in QUALITY_SUPERADMIN or scope.all_access or scope.is_hod or scope.is_rdoer
                or scope.is_director or scope.is_ea)


# ── engine FMS fold (APP.py:2600 _quality_fold_engine_fms) ──────────────────
def _config():
    cfg = {k: v for k, v in QUALITY_FMS_CONFIG.items()}
    hand_dbs = {str(c.get("db") or "").lower() for c in cfg.values()}
    try:
        defs = tasks._q("SELECT d.fms_id, d.title, d.task_db, d.current_version FROM alcovedb_2024.fms_definition d "
                        "WHERE d.is_view = 1 AND d.status = 'published' AND d.current_version IS NOT NULL", limit=500)
    except tasks.mcp_client.NotConnected:
        raise
    except Exception:  # noqa: BLE001 - the portal keeps its hand list then
        return cfg
    for d in defs:
        db, title = str(d.get("task_db") or "").strip(), str(d.get("title") or "").strip()
        if (not db or not title or db.lower() in hand_dbs or title in cfg
                or not re.match(r"^[A-Za-z0-9_]{1,64}$", db)):
            continue
        try:
            stages = sorted({str(r["step_code"]) for r in tasks._q(
                f"SELECT DISTINCT step_code FROM alcovedb_2024.fms_step_decision WHERE fms_id = {int(d['fms_id'])} "
                f"AND version = {int(d['current_version'])} AND counts_as = 'no' AND COALESCE(is_view, 1) = 1",
                limit=200) if r.get("step_code")})
        except tasks.mcp_client.NotConnected:
            raise
        except Exception:  # noqa: BLE001
            stages = []
        maker = None
        if stages:
            try:
                have = {r["COLUMN_NAME"] for r in tasks._q(
                    f"SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = '{db}' "
                    f"AND TABLE_NAME = 'task_updates' AND COLUMN_NAME IN ('submit_emp_id', 'submit_id')", limit=5)}
                maker = "submit_emp_id" if "submit_emp_id" in have else "submit_id" if "submit_id" in have else None
            except tasks.mcp_client.NotConnected:
                raise
            except Exception:  # noqa: BLE001 - the portal's own fallback on a failed lookup
                maker = "submit_emp_id"
        cfg[title] = {"db": db, "engine_auto": True,
                      "self_join": ([{"stages": stages, "maker_col": maker, "backward_only": True,
                                      "step_label": "Correction – returned to previous doer"}]
                                    if (stages and maker) else [])}
        hand_dbs.add(db.lower())
    return cfg


# ── rows (APP.py:2915 _fms_quality_rows) ────────────────────────────────────
def _lits(vals):
    return ",".join("'" + str(v).replace("'", "''") + "'" for v in vals)


def _swap_decision_all(text):
    if not text:
        return text
    return (text.replace("decision='No'", "decision IN ('Yes','No')")
                .replace("decision = 'No'", "decision IN ('Yes','No')")
                .replace("u.decision='No'", "u.decision IN ('Yes','No')"))


def fms_rows(cfg, a, b):
    """Checked attempts of one configured FMS between dates a and b."""
    db = cfg["db"]
    rng = f"BETWEEN '{a:%Y-%m-%d}' AND '{b:%Y-%m-%d}'"
    rows, errs = [], []

    def emit(ec, tid, fs, dec, at, label):
        ec = str(ec or "").strip()
        if ec:
            rows.append({"emp_code": ec, "task_id": tid, "from_stage": fs, "decision": _norm_decision(dec),
                         "actual_time": _as_date(at), "step_label": label})

    def q(sql, database):
        return tasks._q(sql, database=database, limit=5000)

    if cfg.get("support_ticket"):
        try:
            for r in q(f"""SELECT st.solver_emp_code AS ec, st.id AS tid, st.submitted_date AS at
                             FROM alcovedb_2024.support_tickets st
                            WHERE st.solver_emp_code IS NOT NULL AND TRIM(st.solver_emp_code) <> ''
                              AND DATE(st.submitted_date) {rng}
                              AND NOT EXISTS (SELECT 1 FROM alcovedb_2024.ticket_extension_history h
                                               WHERE h.ticket_id = st.id AND h.status = 'Re-Open')""", "alcovedb_2024"):
                emit(r["ec"], r["tid"], "Ticket", "Yes", r["at"], "Ticket handled (no reopen)")
        except tasks.mcp_client.NotConnected:
            raise
        except Exception as e:  # noqa: BLE001
            errs.append(f"support_tickets (yes): {str(e)[:120]}")
        try:
            for r in q(f"""SELECT st.solver_emp_code AS ec, st.id AS tid, MAX(h.timestamp) AS at
                             FROM alcovedb_2024.ticket_extension_history h
                             JOIN alcovedb_2024.support_tickets st ON st.id = h.ticket_id
                            WHERE h.status = 'Re-Open'
                              AND st.solver_emp_code IS NOT NULL AND TRIM(st.solver_emp_code) <> ''
                            GROUP BY st.id, st.solver_emp_code
                           HAVING DATE(MAX(h.timestamp)) {rng}""", "alcovedb_2024"):
                emit(r["ec"], r["tid"], "Re-Open", "No", r["at"], "Re-Open (solver work rejected)")
        except tasks.mcp_client.NotConnected:
            raise
        except Exception as e:  # noqa: BLE001
            errs.append(f"ticket_extension_history (reopen): {str(e)[:120]}")
    elif cfg.get("self_join"):
        specs = cfg["self_join"]
        if isinstance(specs, dict):
            specs = [specs]
        for sj in specs:
            table, label, stages = sj.get("table", "task_updates"), sj["step_label"], sj["stages"]
            if not stages:
                continue
            blame_col = sj.get("blame_col")
            try:
                if blame_col:
                    sql = (f"SELECT t.{blame_col} AS ec, u.task_id AS tid, u.from_stage AS fs, u.decision AS dcn, "
                           f"u.actual_time AS at FROM {db}.{table} u JOIN {db}.tasks t ON t.task_id = u.task_id "
                           f"AND t.is_view = 1 WHERE u.decision IN ('Yes','No') AND u.from_stage IN ({_lits(stages)}) "
                           f"AND DATE(u.actual_time) {rng}")
                else:
                    maker_col = sj.get("maker_col", "submit_id")
                    back = ("AND (u.decision = 'Yes' OR (u.to_stage <> u.from_stage AND u.to_stage <> 'STOP'))"
                            if sj.get("backward_only") else "")
                    wd = (f"u2.from_stage IN ({_lits(sj['maker_stages'])})" if sj.get("maker_stages")
                          else "u2.to_stage = u.from_stage")
                    sql = (f"SELECT sub.wd AS ec, sub.task_id AS tid, sub.from_stage AS fs, sub.decision AS dcn, "
                           f"sub.actual_time AS at FROM (SELECT u.update_id, u.task_id, u.from_stage, u.decision, "
                           f"u.actual_time, (SELECT u2.{maker_col} FROM {db}.{table} u2 WHERE u2.task_id=u.task_id "
                           f"AND {wd} AND u2.update_id<u.update_id ORDER BY u2.update_id DESC LIMIT 1) AS wd "
                           f"FROM {db}.{table} u WHERE u.decision IN ('Yes','No') AND u.from_stage IN ({_lits(stages)}) "
                           f"{back} AND DATE(u.actual_time) {rng}) sub WHERE sub.wd IS NOT NULL AND TRIM(sub.wd) <> ''")
                for r in q(sql, db):
                    emit(r["ec"], r["tid"], r["fs"], r["dcn"], r["at"], label)
            except tasks.mcp_client.NotConnected:
                raise
            except Exception as e:  # noqa: BLE001
                errs.append(f"{db}.{table} ({label}): {str(e)[:120]}")
    elif cfg.get("reject_queries"):
        for rq in cfg["reject_queries"]:
            label, qdb, table = rq["step_label"], rq.get("db", db), rq["table"]
            date_col, dec_col = rq.get("date_col", "submitted_time"), rq.get("decision_col", "decision")
            where_no = rq.get("where") or f"{dec_col} = '{rq.get('decision_val', 'No')}'"
            try:
                for row in q(f"SELECT t.* FROM {qdb}.{table} t WHERE {_swap_decision_all(where_no)} "
                             f"AND DATE(t.{date_col}) {rng}", qdb):
                    tid = row.get("task_id") or row.get("id") or row.get("update_id")
                    fs = row.get("from_stage") or row.get("stage") or label
                    if rq.get("group_col") and rq.get("blame_map"):
                        emp = rq["blame_map"].get(str(row.get(rq["group_col"]) or "").strip().upper())
                        if not emp:
                            continue
                    elif rq.get("fixed_blame"):
                        emp = rq["fixed_blame"]
                    else:
                        emp = row.get(rq.get("blame_col", "actual_emp_id"))
                        if not emp or not str(emp).strip():
                            continue
                    emit(emp, tid, fs, row.get(dec_col), row.get(date_col), label)
            except tasks.mcp_client.NotConnected:
                raise
            except Exception as e:  # noqa: BLE001
                errs.append(f"{qdb}.{table}: {str(e)[:120]}")
    return rows, errs


def _active():
    """APP.py:2773 _quality_active_codes: STATUS <> 'INACTIVE'."""
    return {str(r.get("c") or "").strip().upper() for r in tasks._q(
        "SELECT emp_code AS c FROM alcovedb_2024.employee_master WHERE STATUS <> 'INACTIVE'", limit=5000) if r.get("c")}


def all_rows(a, b, scope_codes=None):
    """APP.py:3410 _quality_all_rows: every attributed row of every tracked
    FMS, ACTIVE employees only, inside scope_codes when a set."""
    active = _active()
    out, errs = [], []
    for name, cfg in _config().items():
        frows, ferr = fms_rows(cfg, a, b)
        errs += ferr
        for r in frows:
            ecu = r["emp_code"].strip().upper()
            if active and ecu not in active:
                continue
            if scope_codes is not None and ecu not in scope_codes:
                continue
            wn, wl = qc_week(r["actual_time"])
            out.append(dict(r, fms_name=name, week_num=wn, week_label=wl,
                            fy_year=qc_fy_start(r["actual_time"]).year if r["actual_time"] else 0))
    return out, errs


def cumulative_lookup(a, b, scope_codes=None):
    """APP.py:8106 _quality_cumulative_lookup: {emp: {total, returns, score}}."""
    rows, errs = all_rows(a, b, scope_codes)
    out = {}
    for r in rows:
        x = out.setdefault(r["emp_code"].strip().upper(), {"total": 0, "returns": 0, "score": 0.0})
        x["total"] += 1
        x["returns"] += r["decision"] == "No"
    for x in out.values():
        x["score"] = score_from(x["returns"], x["total"])
    return out, errs


def q_label(q):
    q = q or {"total": 0, "returns": 0, "score": 0.0}
    return f"Task {q['total']:02d} | Return {q['returns']:02d} | QWND {q['score']:.2f}%"


def _commitments(codes, fy, wn):
    if not codes:
        return {}
    rows = tasks._q(f"SELECT emp_code, commitment_score, remark FROM alcovedb_2024.quality_commitments "
                    f"WHERE fy_year = {int(fy)} AND week_num = {int(wn)} AND UPPER(TRIM(emp_code)) {_COLL} "
                    f"IN ({tasks._in_list(codes)})", limit=len(codes) + 5)
    return {str(r["emp_code"]).strip().upper(): r for r in rows}


# ── tools ───────────────────────────────────────────────────────────────────
def my_score(scope, week="this"):
    me = sorted({scope.me["emp_code"], *scope.me.get("aliases", [])})
    fy, wn = parse_week(week)
    a, b = week_bounds(wn, fy)
    rows, errs = all_rows(a, b, set(me))
    rows = [r for r in rows if r["week_num"] == wn]
    ret = [r for r in rows if r["decision"] == "No"]
    c = _commitments(me, fy, wn)
    com = next(iter(c.values()), None)
    return {"week": f"Week - {wn}", "dates": f"{a:%d %b} – {b:%d %b %Y}", "checked_tasks": len(rows),
            "returns": len(ret), "qwnd_pct": score_from(len(ret), len(rows)),
            "returned_tasks": [{"fms": r["fms_name"], "task_id": r["task_id"], "step": r["from_stage"],
                                "why": r["step_label"], "date": f"{r['actual_time']:%d %b}" if r["actual_time"] else ""}
                               for r in sorted(ret, key=lambda r: r["actual_time"] or date.min)][:40],
            "commitment_for_next_week": (com or {}).get("commitment_score"),
            "notes": ["Quality Score = -(returns ÷ checked tasks); 0% is best. A return is a 'No' at a checker "
                      "step blamed on the doer who sent the work in, or a re-opened support ticket."],
            **({"sources_failed": errs} if errs else {})}


def _period(week, date_from, date_to):
    if date_from:
        a, b, _ = tasks.period_range("range", date_from, date_to or date_from)
        return a, b, None, None
    if week:
        fy, wn = parse_week(week)
        a, b = week_bounds(wn, fy)
        return a, b, fy, wn
    today = tasks.now().date()
    return qc_fy_start(today), today, None, None          # the MIS default: FY start → today


def team_mis(scope, who="", week="", date_from="", date_to="", view="week"):
    vis = visible_codes(scope)
    a, b, fy, wn = _period(week, date_from, date_to)
    if who and who.strip().lower() not in ("team", "all", "everyone", "my team"):
        if vis is None:
            import actions
            code = actions.find_one(who)["code"]
        else:
            codes = tasks.resolve_people(scope, who)
            codes = [c for c in codes if c in vis]
            if len(codes) != 1:
                raise tasks.ScopeError("Name one person in your team (name or employee code).")
            code = codes[0]
        rows, errs = all_rows(a, b, {code})
        if wn:
            rows = [r for r in rows if r["week_num"] == wn]
        rows.sort(key=lambda r: (r["week_num"], r["actual_time"] or date.min))
        ret = [r for r in rows if r["decision"] == "No"]
        name = tasks.names_for([code]).get(code, code)
        return {"person": name, "emp_code": code, "period": f"{a:%d %b %Y} – {b:%d %b %Y}",
                "checked_tasks": len(rows), "returns": len(ret), "qwnd_pct": score_from(len(ret), len(rows)),
                "returned": [{"fms": r["fms_name"], "task_id": r["task_id"], "step": r["from_stage"],
                              "week": r["week_label"], "date": f"{r['actual_time']:%d %b}" if r["actual_time"] else ""}
                             for r in ret][:40], **({"sources_failed": errs} if errs else {})}
    rows, errs = all_rows(a, b, vis)
    if wn:
        rows = [r for r in rows if r["week_num"] == wn]
    agg = {}
    cumulative = (view or "").lower() == "all" and not wn
    for r in rows:
        k = (r["emp_code"].upper(),) if cumulative else (r["emp_code"].upper(), r["fy_year"], r["week_num"])
        x = agg.setdefault(k, {"emp_code": r["emp_code"].upper(), "week": None if cumulative else r["week_label"],
                               "total_task": 0, "total_return": 0})
        x["total_task"] += 1
        x["total_return"] += r["decision"] == "No"
    out = list(agg.values())
    if cumulative:                                       # ?view=all keeps only people with a return
        out = [x for x in out if x["total_return"] > 0]
    names = tasks.names_for(sorted({x["emp_code"] for x in out if tasks._CODE_RE.match(x["emp_code"])}))
    for x in out:
        x["name"] = names.get(x["emp_code"], x["emp_code"])
        x["qc_pct"] = score_from(x["total_return"], x["total_task"])
    out.sort(key=lambda x: (x["name"].lower(), x["week"] or ""))
    return {"period": f"{a:%d %b %Y} – {b:%d %b %Y}", "scope": "everyone" if vis is None else f"{len(vis)} people",
            "employees": len({x["emp_code"] for x in out}), "total_task": sum(x["total_task"] for x in out),
            "total_return": sum(x["total_return"] for x in out), "rows": out[:60],
            "rows_not_listed": max(0, len(out) - 60), **({"sources_failed": errs} if errs else {})}


def prepare_commitment(scope, phone, who="me", week="this", commitment="", remark=""):
    commitment = re.sub(r"\s+", " ", str(commitment or "")).strip()[:50]
    remark = re.sub(r"\s+", " ", str(remark or "")).strip()[:1000]
    if not commitment:
        raise tasks.ScopeError("Say the committed quality score for the following week (e.g. '0%').")
    vis = visible_codes(scope)
    if who in ("", None, "me"):
        code = scope.me["emp_code"]
    elif vis is None:
        import actions
        code = actions.find_one(who)["code"]
    else:
        codes = [c for c in tasks.resolve_people(scope, who) if c in vis]
        if len(codes) != 1:
            raise tasks.ScopeError("Name one person you can see on the Quality dashboard.")
        code = codes[0]
    if vis is not None and code not in vis:
        raise tasks.ScopeError("You can't see that person on the Quality dashboard.")
    fy, wn = parse_week(week)
    name = tasks.names_for([code]).get(code, code)
    summary = (f"Save {name}'s quality commitment for Week - {wn + 1} (from Week - {wn}, FY {fy}-{str(fy + 1)[-2:]}): "
               f"{commitment}" + (f". Remark: {remark}" if remark else "") + ".")
    return features.propose(phone, NAME, "commit", {"emp": code, "fy_year": fy, "week_num": wn,
                                                    "commitment": commitment, "remark": remark},
                            summary, scope.me["emp_code"])


def _commit(params, actor, phone):
    """APP.py:3740 quality_dashboard_mis_commit: scope re-checked, then the
    portal's upsert on (emp_code, fy_year, week_num)."""
    import writes
    emp = tasks._code(params["emp"])
    fy, wn = int(params["fy_year"]), int(params["week_num"])
    commitment = str(params.get("commitment") or "").strip()[:50]
    remark = str(params.get("remark") or "").strip()
    if not commitment or not wn:
        return "Not saved: the commitment and week are required."
    actor = tasks._code(actor)
    with writes.tx() as cur:
        def q(sql):
            cur.execute(sql)
            return cur.fetchall()
        vis = visible_codes(tasks.Scope({"emp_code": actor, "aliases": []}, {actor}), q)
        if vis is not None and emp not in vis:
            raise writes.WriteError("you can't see that person on the Quality dashboard any more.")
        cur.execute("""INSERT INTO alcovedb_2024.quality_commitments
                           (emp_code, fy_year, week_num, target_week_num, commitment_score, remark,
                            submitted_by, submitted_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                       ON DUPLICATE KEY UPDATE commitment_score = VALUES(commitment_score),
                           remark = VALUES(remark), target_week_num = VALUES(target_week_num),
                           submitted_by = VALUES(submitted_by), submitted_at = NOW()""",
                    (emp, fy, wn, wn + 1, commitment, remark, actor))
    return f"Saved: quality commitment {commitment} for Week - {wn + 1}."


TOOLS = [
    {"name": "quality_my_score", "who": "all",
     "description": "The asker's own Quality Score for one QC week: tasks checked, returns, QWND %, the returned "
                    "tasks and their commitment. Use for 'my quality score'.",
     "input_schema": {"type": "object", "properties": {
         "week": {"type": "string", "description": "'this' (default), 'last', or a QC week number."}},
         "additionalProperties": False}},
    {"name": "quality_team_mis", "who": _team_ok,
     "description": "Quality MIS for an HOD / director / EA: per person and QC week, tasks checked, returns and "
                    "QWND %, for the people the portal lets them see; or one person's checked tasks. "
                    "Default period: this financial year.",
     "input_schema": {"type": "object", "properties": {
         "who": {"type": "string", "description": "Omit or 'team' for everyone visible; a name or code for one person."},
         "week": {"type": "string", "description": "'this', 'last' or a QC week number."},
         "date_from": {"type": "string", "description": "YYYY-MM-DD (instead of week)."},
         "date_to": {"type": "string", "description": "YYYY-MM-DD."},
         "view": {"type": "string", "enum": ["week", "all"],
                  "description": "'all' = one cumulative row per person who had a return."}},
         "additionalProperties": False}},
    {"name": "prepare_quality_commitment", "who": "all",
     "description": "Save a quality commitment (target score) for the FOLLOWING QC week, for the asker or someone "
                    "they can see on the Quality dashboard. The asker must confirm with YES.",
     "input_schema": {"type": "object", "properties": {
         "who": {"type": "string", "description": "'me' (default), or a name / code."},
         "week": {"type": "string", "description": "The week the commitment is made in: 'this' (default) or 'last' "
                                                   "or a QC week number; it applies to the week after."},
         "commitment": {"type": "string", "description": "The committed score, e.g. '0%'."},
         "remark": {"type": "string"}},
         "required": ["commitment"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "quality_my_score":
        return my_score(scope, args.get("week") or "this")
    if name == "quality_team_mis":
        return team_mis(scope, args.get("who", ""), args.get("week", ""), args.get("date_from", ""),
                        args.get("date_to", ""), args.get("view", "week"))
    if name == "prepare_quality_commitment":
        return prepare_commitment(scope, phone, args.get("who") or "me", args.get("week") or "this",
                                  args.get("commitment", ""), args.get("remark", ""))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {"commit": _commit}
JOBS = []
