"""
Master PC desk on WhatsApp (owner, 11-Dec-2026): New Intrasite V2's
/dashboard_mpc_V2 "Master PC" tab and its per-row follow-up (revision) box.

Portal references (New Intrasite V2/APP.py):
  who        is_pc_followup_desk() = PC_DESK_IDS | PC_ALLOWED      :30920, :14716
             (only they get followup_rows and may log a follow-up,
              submit_task_mpc_V2 :35499)
  list       _build_pc_dashboard_data() followup_rows               :32889
             sources _pc_fetch_all_sources()                        :32799
               FMS  _pc_fetch_pending_db()                          :31476
               Support Ticket _pc_fetch_support_tickets()           :31625
               ERP Bill / Billing Data _pc_fetch_erp_bill()         :31759
               Checklist _pc_fetch_checklist()                      :31852
               Gate In/Out _pc_fetch_gate_in_out()                  :31942
               RFI _pc_fetch_rfi()                                  :32016
             inactive doers dropped _pc_drop_inactive()             :31453
             follow-ups pc_followup.followups (is_view = 1)         :32460
             desk day _pc_followup_due_on()                         :31214
  write      _pc_log_revision()                                     :35580
             native Gate In/Out / RFI stores _pc_native_followup_write :32239
             the portal never DELETEs a follow-up; withdrawal is is_view = 0 :30825

Deliberate differences (reported to the owner):
  * The desk list does not read the "stage entered" time of FMS steps
    (_pc_stage_entered_sql needs task_updates columns the read-only MCP server
    cannot list), so an FMS follow-up logged on an EARLIER visit to the same
    step still counts on the list. The write path (ACTIONS) does use it.
  * Gate In/Out doers come from LINK_PERMISSION_GATE_IN_OUT in the portal;
    the bot shows only the Link-3 doer (gtn_request_si) and never drops a gate
    row for inactive doers.
  * The FMS display name stored with a follow-up (followups.fms_name) is the
    name the portal itself stored for that task / schema before
    (get_fms_display_name's maps are not copied), else the row's fms_name.
  * prepare_pc_followup only offers tasks that are on the asker's desk list
    right now (pending AND due), the rows the portal shows a follow-up button
    on; the confirmed write then re-checks everything _pc_log_revision checks.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta

import features
import tasks

log = logging.getLogger("features.pc_desk")

NAME = "pc_desk"
PROMPT = ("- Master PC desk (PC follow-up desk only): pc_desk_list shows overdue tasks due for follow-up "
          "today (FMS, checklist, ticket, ERP bill, Gate In/Out, RFI, MOM) with refs like 'fms_purchase_26|123'; "
          "prepare_pc_followup logs the next revision R1, R2 ... with a new date AND time (asker must say YES).")

# APP.py:30920 PC_DESK_IDS and APP.py:14716 PC_ALLOWED; is_pc_followup_desk() = their union.
PC_DESK_IDS = {"AR001982", "AR002219", "AR000623", "AR000367", "AR000773", "AR002251", "AR002252"}
PC_ALLOWED = {"AR001982", "AR002219", "AR000623", "AR000367", "AR000773", "AR002251", "AR002252"}
DESK = PC_DESK_IDS | PC_ALLOWED

PC_MIN_DEADLINE = date(2026, 4, 1)                       # APP.py PC_MIN_DEADLINE
PC_FOLLOWUP = "`pc_followup`.`followups`"                # APP.py:30798
PC_SUPPORT_TICKET_DB, PC_CHECKLIST_DB, PC_ERP_BILL_DB = "support_ticket", "checklist", "erp_bill"
PC_GATE_DB, PC_RFI_DB = "gate_in_out", "rfi"
PC_NATIVE_FOLLOWUP_DBS = {PC_GATE_DB, PC_RFI_DB}         # APP.py:31939
VIRTUAL = {PC_SUPPORT_TICKET_DB, PC_CHECKLIST_DB, PC_ERP_BILL_DB, PC_GATE_DB, PC_RFI_DB}

# APP.py:29638 EXCLUDED_DBS + PC_TALLY_EXCLUDE_SUBSTR (checklist / delegation)
EXCLUDED_DBS = {
    "information_schema", "mysql", "performance_schema", "sys", "phpmyadmin", "bill_erp_data",
    "alcove_checklist", "checklist_data", "alcove_milap_db", "alcovedb_2024", "curing",
    "customer_handover_process", "customer_handover_process_triveni", "crm_2025", "fms_test",
    "fmsgui_test", "fms_con_sangamtask_bas", "fms_con_sangam_bas", "fms_con_sangamparallel_bas",
    "fms_con_sangamtask", "fms_con_sangam", "fms_con_sangamparallel", "fms_con_trivenitask_bat",
    "fms_con_triveni_bat", "fms_con_triveniparallel_bat", "fms_triveni_task", "fms_triveni_main",
    "fms_con_duetstask_bad", "fms_con_duets_bad", "fms_con_duetsparallel_bad",
    "fms_con_curvetask_bad", "fms_con_curve_bad", "fms_con_curveparallel_bad",
    "fms_curve_task", "fms_curve_main", "fms_curve_parallel",
}
_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")

# APP.py:30893 PC_PENDING_WHERE (looked up with the schema name as discovered)
_PC_NOT_TERMINAL = "LOWER(`status`) NOT IN ('completed','done','cancelled','canceled','cancel','rejected')"
PC_PENDING_WHERE = {"requisition_issue": _PC_NOT_TERMINAL, "help_slip": _PC_NOT_TERMINAL}
PC_POOL_IS_DOER = {"fms_budget_new": "emp_code"}                       # APP.py PC_POOL_IS_DOER
PC_HOD_STAGE_DOER = {"fms_hrrecruitment": ("P0", "P6", "P8", "P13")}   # APP.py PC_HOD_STAGE_DOER
PC_DEADLINE_EXPR = {                                                   # APP.py PC_DEADLINE_EXPR
    "mom": ("TIMESTAMP(COALESCE(`revision_date`, `task_date`), '23:59:59')",
            "TIMESTAMP(`task_date`, '23:59:59')", "`meeting_date`"),
}
_DOER_COLS = ("actual_emp_code", "actual_emp_id", "emp_code", "employee_code", "allocate_emp_code",
              "allocate_emp_id", "created_emp_id", "submit_emp_id")    # _pc_fetch_pending_db doer_col
_WRITE_DOER_COLS = ("actual_emp_code", "actual_emp_id", "emp_code", "employee_code")  # resolve_task_columns
_HOD_COLS = ("hod_emp_code", "hod_id", "hod_code")
_PC_LABEL_JUNK = ("None", "NULL")                                     # APP.py:29713
_PC_NAME_IS_PERSON = {"new_material_creation_fms", "new_labour_creation_fms",
                      "labour_material_modification_merge_db1", "labour_material_modification_merge_db2"}
_PC_LABEL_SEP = " - "
# APP.py:912 HOD_LIVE_COLUMNS, the (schema, 'tasks') entries: HOD = emp_hod(<doer column>)
HOD_LIVE_TASKS = {
    "assets_liability_fms": "actual_emp_id", "fms_ba_sangam": "actual_emp_id",
    "fms_ba_triveni": "actual_emp_id", "fms_ba_triveni_mall": "actual_emp_id",
    "fms_ba_duets": "actual_emp_id", "fms_ba_curve": "actual_emp_id",
    "fms_con_sangamtask_bas": "actual_emp_code", "fms_con_triveni_bat": "actual_emp_code",
    "fms_curve_task": "actual_emp_code", "fms_exit_process_annex": "actual_emp_id",
    "labour_material_modification_merge_db1": "actual_emp_code",
    "sales_booking_home_loan_fms": "actual_emp_id", "sales_agreement_fms": "actual_emp_id",
    "survey": "emp_id", "dochandover": "actual_emp_code",
    "fms_amendment_requisition_all_project": "actual_emp_id",
    "fms_amendment_requisition_new_kolkata": "actual_emp_id",
    "fms_boq_estimation_26": "actual_emp_code", "fms_budget_new": "actual_emp_code",
    "fms_con_curvetask_bad": "actual_emp_code", "fms_con_duets_bad": "actual_emp_code",
    "fms_con_duetsparallel_bad": "actual_emp_code", "fms_con_sangam": "actual_emp_id",
    "fms_con_sangam_bas": "actual_emp_code", "fms_con_sangamparallel": "actual_emp_code",
    "fms_con_sangamparallel_bas": "actual_emp_code", "fms_con_sangamtask": "actual_emp_id",
    "fms_con_triveniparallel_bat": "actual_emp_code", "fms_con_trivenitask_bat": "actual_emp_code",
    "fms_contractor_finalization_process": "actual_emp_id", "fms_curve_main": "actual_emp_code",
    "fms_curve_parallel": "actual_emp_code", "fms_emergency_work": "actual_emp_code",
    "fms_new_contractor_registration_2026": "actual_emp_code", "fms_triveni_task": "actual_emp_code",
    "fmsgui_test": "actual_emp_id", "hr_joining_fms": "actual_emp_id",
    "fms_con_curve_bad": "actual_emp_code", "fms_con_curveparallel_bad": "actual_emp_code",
    "fms_con_duetstask_bad": "actual_emp_code", "fms_purchase_26": "actual_emp_code",
    "fms_triveni_cam_petty_cash": "actual_emp_id", "new_task_creation_fms": "actual_emp_id",
    "process_change_request_form": "actual_emp_id", "sales_collection_fms": "actual_emp_code",
    "form_12bb": "actual_emp_id", "fms_new_contractor_registration": "actual_emp_id",
    "fms_new_vendor_registration_2026": "actual_emp_code", "fms_overhead_details_sangam": "actual_emp_id",
    "fms_petty_cash_2026": "actual_emp_code",
}

# ERP bill pending rule, verbatim from APP.py:31715-31757
_ERP_BILL_FRESH = ("(t.fetched_at IS NOT NULL AND (t.transaction_id >= 7000000000000000 OR t.fetched_at >= "
                   "(SELECT MAX(x.fetched_at) FROM bill_erp_data.task_updates x "
                   "WHERE x.transaction_id < 7000000000000000) - INTERVAL 15 MINUTE))")
_ERP_BILL_NOT_GODOWN = "COALESCE(t.to_user_category, '') <> 'Godown'"
_ERP_BILL_ERP_PENDING = "(t.transaction_id >= 7000000000000000 OR t.status_description = 'Pending')"
PC_ERP_BILL_PENDING = ("t.is_view = 1 AND t.actual_time IS NULL AND " + _ERP_BILL_NOT_GODOWN +
                       " AND " + _ERP_BILL_FRESH + " AND " + _ERP_BILL_ERP_PENDING)
_PC_ERP_BILL_TASK_NAME = "COALESCE(NULLIF(TRIM(t.token_name), ''), NULLIF(TRIM(t.token_type), ''))"
_PC_AUDITOR_RE = re.compile(r"^(external )?auditor[0-9]*$")

# Gate In/Out link ladder, APP.py:19017 GATE_IN_OUT_PENDING_LADDER
GATE_LADDER = (("Link-1", "planned_link1", "unloading_time"), ("Link-2", "planned_link2", "qc_datetime"),
               ("Link-3", "planned_link3", "si_timestamp"), ("Link-4", "planned_link4", "datetime4"),
               ("Link-5", "planned_link5", "date_time5"), ("Link-6", "planned_link6", "date_time6"))
LINK_WISE_DESCRIPTION = {"link1": "Unloading point", "link2": "Material Acceptance (QC Status)",
                         "link3": "Material Acceptance (SI Status)", "link4": "Unloading Completion",
                         "link5": "Gate In Out Status", "link6": "PO Invoice Status"}   # APP.py:18945


def _gate_case(then):
    whens = " ".join(f"WHEN g.{p} IS NOT NULL AND g.{a} IS NULL THEN " + (f"'{lk}'" if then == "link" else f"g.{p}")
                     for lk, p, a in GATE_LADDER)
    return f"CASE WHEN g.date_time6 IS NOT NULL THEN NULL {whens} END"


GATE_LINK_SQL, GATE_PLANNED_SQL = _gate_case("link"), _gate_case("planned")
GATE_WHERE_SQL = ("g.date_time6 IS NULL AND ("
                  + " OR ".join(f"(g.{p} IS NOT NULL AND g.{a} IS NULL)" for _, p, a in GATE_LADDER) + ")")

SOURCE_LABEL = {PC_SUPPORT_TICKET_DB: "Support Ticket", PC_CHECKLIST_DB: "Checklist",
                PC_ERP_BILL_DB: "ERP Bill", PC_GATE_DB: "Gate In/Out", PC_RFI_DB: "RFI"}


# ── who ─────────────────────────────────────────────────────────────────────
def desk_code(scope):
    """The asker's code on the follow-up desk, or None (is_pc_followup_desk)."""
    for c in [scope.me.get("emp_code"), *scope.me.get("aliases", [])]:
        if str(c or "").strip().upper() in DESK:
            return str(c).strip().upper()
    return None


def _is_desk(scope):
    return desk_code(scope) is not None


# ── helpers ─────────────────────────────────────────────────────────────────
def _dt(v):
    if v in (None, "", "None"):
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    return tasks._d(v)


def due_on(deadline, holidays):
    """APP.py:31214 _pc_followup_due_on: first working day (not Sunday, not a
    holiday) after the deadline's date."""
    if not deadline:
        return None
    d = deadline.date() + timedelta(days=1)
    while d.weekday() == 6 or d in holidays:
        d += timedelta(days=1)
    return d


def _pick(cols, *cands):
    return next((c for c in cands if c in cols), None)


def _t(expr):
    return tasks._txt(expr)


def _label_expr(db, cols):
    """APP.py:29730 pc_task_label_expr."""
    def clean(col):
        e = f"NULLIF(TRIM(`{col}`), '')"
        for junk in _PC_LABEL_JUNK:
            e = f"NULLIF({e}, '{junk}')"
        return e
    details = clean("task_details") if "task_details" in cols else None
    name = clean("task_name") if "task_name" in cols else None
    plain = clean("task") if "task" in cols else None
    if str(db).lower() in _PC_NAME_IS_PERSON:
        name = None
    parts = [x for x in (name, details, plain) if x]
    if not parts:
        return "'(no name)'"
    if len(parts) == 1:
        return f"COALESCE({parts[0]}, '(no name)')"
    return f"COALESCE(NULLIF(CONCAT_WS('{_PC_LABEL_SEP}', {', '.join(parts)}), ''), '(no name)')"


def _deadline_exprs(db, cols):
    planned = "`planned_end_time`" if "planned_end_time" in cols else "NULL"
    first = "`1st_planned_end_time`" if "1st_planned_end_time" in cols else "NULL"
    created = "`created_at`" if "created_at" in cols else "NULL"
    return PC_DEADLINE_EXPR.get(str(db).lower(), (planned, first, created))


# ── discovery: every schema with a `tasks` table (APP.py:30408, REQUIRED_TABLES = {'tasks'}) ──
_disc = {"at": 0.0, "cols": {}}


def _db_ok(s):
    s2 = (s or "").lower()
    return bool(_IDENT.match(s or "")) and s2 not in EXCLUDED_DBS and "checklist" not in s2 and "delegation" not in s2


def _desk_dbs():
    """{schema: {columns of its tasks table}}, cached for an hour."""
    if time.time() - _disc["at"] < 3600 and _disc["cols"]:
        return _disc["cols"]
    import config
    import db_direct
    import mcp_client
    out = {}
    if config.DATA_SOURCE != "mcp" and db_direct.configured():
        try:
            for r in db_direct.query("SELECT TABLE_SCHEMA AS s, COLUMN_NAME AS c FROM INFORMATION_SCHEMA.COLUMNS "
                                     "WHERE TABLE_NAME = 'tasks'", limit=20000):
                if _db_ok(r.get("s")):
                    out.setdefault(r["s"], set()).add(r.get("c"))
        except db_direct.DirectDBError:
            out = {}
    if not out:
        hits = mcp_client.call_tool("search_objects", {"pattern": "tasks"}) or {}
        dbs = sorted({h["database"] for h in hits.get("matches", [])
                      if h.get("table", "") == "tasks" and _db_ok(h.get("database"))})

        def cols_of(db):
            try:
                d = mcp_client.call_tool("describe_table", {"database": db, "table": "tasks"}) or {}
                return db, {c.get("name") for c in d.get("columns", [])}
            except mcp_client.NotConnected:
                raise
            except Exception:  # noqa: BLE001
                return db, set()
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(6) as ex:
            out = {db: cols for db, cols in ex.map(cols_of, dbs) if cols}
    _disc.update(at=time.time(), cols=out)
    return out


# ── the pending sources ─────────────────────────────────────────────────────
def _fms_branch(db, cols):
    """One SELECT in _pc_fetch_pending_db's shape (APP.py:31476)."""
    if "task_id" not in cols or "status" not in cols:
        return None
    doer_col = _pick(cols, *_DOER_COLS)
    hod_col = _pick(cols, *_HOD_COLS)
    e = lambda c: f"`{c}`" if c else "NULL"  # noqa: E731
    pool = PC_POOL_IS_DOER.get(db.lower())
    doer_e = f"CONCAT_WS(',', {e(doer_col)}, `{pool}`)" if pool and pool in cols and pool != doer_col else e(doer_col)
    hod_stages = PC_HOD_STAGE_DOER.get(db.lower())
    if hod_stages and "current_stage" in cols and hod_col:
        lst = ", ".join(f"'{s}'" for s in hod_stages)
        doer_e = f"CASE WHEN `current_stage` IN ({lst}) THEN `{hod_col}` ELSE {doer_e} END"
    planned, first, created = _deadline_exprs(db, cols)
    stage = "`current_stage`" if "current_stage" in cols else "NULL"
    fms = "`fms_name`" if "fms_name" in cols else "NULL"
    where = [PC_PENDING_WHERE.get(db, "LOWER(`status`) = 'pending'")]
    if "current_stage" in cols:
        where += ["`current_stage` NOT IN ('Completed', 'Estimation')", "UPPER(TRIM(`current_stage`)) <> 'STOP'"]
    if "is_view" in cols:
        where.append("`is_view` = 1")
    return (f"SELECT {_t(repr(db))} AS source_db, {_t('`task_id`')} AS task_id, {_t(_label_expr(db, cols))} AS task_name, "
            f"{_t(stage)} AS current_stage, {planned} AS planned_end_time, {first} AS first_planned, "
            f"{created} AS created_at, NULL AS stage_entered, {_t(fms)} AS fms_name, {_t(doer_e)} AS doer_code "
            f"FROM `{db}`.`tasks` WHERE {' AND '.join(where)}")


def _union(branches):
    groups, cur = [], []
    for br in branches:
        if cur and len(" UNION ALL ".join(cur + [br])) > 7500:
            groups.append(cur)
            cur = []
        cur.append(br)
    if cur:
        groups.append(cur)
    rows, failed = [], []
    for g in groups:
        try:
            rows += tasks._q(" UNION ALL ".join(g), limit=5000)
        except tasks.mcp_client.NotConnected:
            raise
        except Exception as exc:  # noqa: BLE001
            failed.append(f"FMS group ({len(g)} schemas): {str(exc)[:120]}")
    return rows, failed


def _fetch_fms():
    dbs = _desk_dbs()
    return _union([b for db, cols in sorted(dbs.items()) if (b := _fms_branch(db, cols))])


def _fetch_tickets():
    """APP.py:31625 _pc_fetch_support_tickets."""
    rows = tasks._q("""
        SELECT id AS task_id, task_name, status AS current_stage, solver_emp_code AS doer_code,
               COALESCE(complete_date, new_complete_date) AS first_planned,
               COALESCE(new_complete_date, complete_date) AS planned_end_time,
               CASE WHEN status IN ('Revision', 'Re-Open') THEN action_time END AS stage_entered,
               submitted_date AS created_at
          FROM alcovedb_2024.support_tickets
         WHERE status IN ('Pending', 'Revision', 'Re-Open')""", limit=5000)
    for r in rows:
        r["source_db"] = PC_SUPPORT_TICKET_DB
        r["fms_name"] = "Support Ticket - Revision" if r.get("current_stage") == "Revision" else "Support Ticket"
    return rows


def _fetch_erp_bill():
    """APP.py:31759 _pc_fetch_erp_bill."""
    rows = tasks._q(f"""
        SELECT t.transaction_id AS task_id, {_PC_ERP_BILL_TASK_NAME} AS task_name,
               t.to_user_category AS current_stage, t.actual_emp_code AS doer_code,
               t.planned_time AS first_planned, t.planned_time AS planned_end_time, t.tdate AS created_at,
               IF(t.transaction_id >= 7000000000000000, t.token_description, t.token_id) AS erp_token_id,
               t.transaction_id >= 7000000000000000 AS is_bwms, t.to_user AS erp_to_user
          FROM bill_erp_data.task_updates t
         WHERE {PC_ERP_BILL_PENDING}""", database="bill_erp_data", limit=5000)
    for r in rows:
        r["source_db"] = PC_ERP_BILL_DB
        r["fms_name"] = "Billing Data" if str(r.get("is_bwms")) in ("1", "True") else "ERP Bill"
        r["task_name"] = (r.get("task_name") or "").strip() or "(ERP token)"
        if not str(r.get("doer_code") or "").strip() and _PC_AUDITOR_RE.match(str(r.get("erp_to_user") or "").strip().lower()):
            r["doer_code"], r["doer_name"] = "AUDITOR", "Auditor"
    return rows


def _fetch_checklist():
    """APP.py:31852 _pc_fetch_checklist: each task's latest due repetition, not done."""
    m = f"'{PC_MIN_DEADLINE:%Y-%m-%d}'"
    rows = tasks._q(f"""
        SELECT c.id AS task_id, c.task_name, c.frequency, c.EMP_ID AS doer_code, c.dates AS planned_end_time
          FROM alcove_checklist.checklist_data c
          JOIN (SELECT EMP_ID, task_name, frequency, MAX(dates) AS latest
                  FROM alcove_checklist.checklist_data
                 WHERE dates >= {m} AND dates <= NOW()
                 GROUP BY EMP_ID, task_name, frequency) l
            ON l.EMP_ID <=> c.EMP_ID AND l.task_name <=> c.task_name
           AND l.frequency <=> c.frequency AND l.latest = c.dates
         WHERE c.actual_date IS NULL AND c.dates >= {m} AND c.dates <= NOW()""",
                    database="alcove_checklist", limit=5000)
    out = []
    for r in rows:
        if not str(r.get("doer_code") or "").strip():      # no EMP_ID: kept off the desk (APP.py:32826)
            continue
        out.append({"source_db": PC_CHECKLIST_DB, "task_id": r.get("task_id"), "fms_name": "Checklist",
                    "task_name": (r.get("task_name") or "").strip() or "(checklist task)",
                    "current_stage": f"Freq {r['frequency']}" if r.get("frequency") else "Checklist",
                    "planned_end_time": r.get("planned_end_time"), "first_planned": r.get("planned_end_time"),
                    "created_at": r.get("planned_end_time"), "doer_code": r.get("doer_code")})
    return out


def _fetch_gate():
    """APP.py:31942 _pc_fetch_gate_in_out."""
    rows = tasks._q(f"""
        SELECT g.task_id, g.project, g.vehicle, g.challan, g.vendor_name, g.materials, g.gtn_request_si,
               {GATE_LINK_SQL} AS pending_link, {GATE_PLANNED_SQL} AS planned_time
          FROM gate_in_out.gate_in_out g WHERE {GATE_WHERE_SQL}""", database="gate_in_out", limit=5000)
    out, seen = [], set()
    for r in rows:
        tid = str(r.get("task_id") or "").strip()
        if not tid or tid in seen:
            continue
        seen.add(tid)
        bits = [b for b in (r.get("vendor_name"), r.get("materials"), r.get("vehicle"), r.get("challan")) if b]
        link = r.get("pending_link")
        doer = ""
        if str(link or "").lower().replace("-", "") == "link3":     # get_pending_doer_gate_in_out, Link-3 rule
            val = str(r.get("gtn_request_si") or "").strip()
            doer = val.split("-")[0].strip() if val and val != "No" else ""
        out.append({"source_db": PC_GATE_DB, "task_id": tid, "fms_name": "Gate In/Out",
                    "task_name": " · ".join(str(b).strip() for b in bits) or "(gate movement)",
                    "current_stage": link or "—", "planned_end_time": r.get("planned_time"),
                    "first_planned": r.get("planned_time"), "created_at": None, "doer_code": doer})
    return out


def _fetch_rfi():
    """APP.py:32016 _pc_fetch_rfi."""
    rows = tasks._q("""
        SELECT r.id AS task_id, r.tower_id, r.location_details, r.related_to, r.departments,
               r.tower_in_charge, r.check_datetime, r.created_at,
               CASE WHEN r.link2 IS NULL THEN 'LINK2' ELSE 'LINK3' END AS pending_link
          FROM rfi.rfi r
         WHERE (r.status IS NULL OR r.status <> 'Approved') AND (r.link2 IS NULL OR r.link3 IS NULL)""",
                    database="rfi", limit=5000)
    out = []
    for r in rows:
        bits = [b for b in (r.get("tower_id"), r.get("location_details"), r.get("related_to"), r.get("departments")) if b]
        out.append({"source_db": PC_RFI_DB, "task_id": r.get("task_id"), "fms_name": "RFI",
                    "task_name": " · ".join(str(b).strip() for b in bits) or "(RFI)",
                    "current_stage": r.get("pending_link") or "—", "planned_end_time": r.get("check_datetime"),
                    "first_planned": r.get("check_datetime"), "created_at": r.get("created_at"),
                    "doer_code": r.get("tower_in_charge")})
    return out


def _holidays():
    """APP.py:31186 _pc_holidays (a failed read: only Sundays skipped)."""
    try:
        rows = tasks._q("SELECT `date` FROM alcove_checklist.holidaylist", database="alcove_checklist", limit=2000)
    except tasks.mcp_client.NotConnected:
        raise
    except Exception:  # noqa: BLE001
        return frozenset()
    return frozenset(d.date() for d in (_dt(r.get("date")) for r in rows) if d)


def _inactive():
    """APP.py:31424 _pc_inactive_codes: a failed read drops nobody."""
    try:
        rows = tasks._q("SELECT UPPER(TRIM(emp_code)) AS c FROM alcovedb_2024.employee_master "
                        "WHERE UPPER(TRIM(IFNULL(STATUS,''))) = 'INACTIVE'", limit=5000)
    except tasks.mcp_client.NotConnected:
        raise
    except Exception:  # noqa: BLE001
        return set()
    return {r["c"] for r in rows if r.get("c")}


def _followups():
    """{(source_db, task_id): [items by followup_no, id]} of live follow-ups
    (APP.py:32460 _pc_load_followups_db), read in pages of 5000 by id."""
    out, last = {}, 0
    for _ in range(20):
        rows = tasks._q(f"SELECT id, source_db, task_id, followup_no, followup_date, current_stage, created_at "
                        f"FROM {PC_FOLLOWUP} WHERE is_view = 1 AND id > {int(last)} ORDER BY id LIMIT 5000",
                        database="pc_followup", limit=5000)
        for r in rows:
            out.setdefault((str(r["source_db"]), str(r["task_id"])), []).append(
                {"id": int(r["id"]), "no": int(r.get("followup_no") or 0), "date": _dt(r.get("followup_date")),
                 "stage": str(r.get("current_stage") or "").strip(), "logged": _dt(r.get("created_at"))})
        if len(rows) < 5000:
            break
        last = rows[-1]["id"]
    for v in out.values():
        v.sort(key=lambda it: (it["no"], it["id"]))
    return out


def _names(codes):
    codes = sorted({c for c in codes if tasks._CODE_RE.match(c)})
    out = {}
    for i in range(0, len(codes), 300):
        out.update(tasks.names_for(codes[i:i + 300]))
    return out


# ── the desk (followup_rows) ────────────────────────────────────────────────
_cache = {"at": 0.0, "data": None}
_lock = threading.Lock()
CACHE_S = 120


def desk(force=False):
    """The Master PC desk for a follow-up desk ID: every pending task, any
    doer, whose follow-up is due today, most overdue first. Cached 2 minutes."""
    with _lock:
        if not force and _cache["data"] is not None and time.time() - _cache["at"] < CACHE_S:
            return _cache["data"]
    t_now = tasks.now().replace(tzinfo=None)
    today = t_now.date()
    pending, failed = [], []
    rows, errs = _fetch_fms()
    pending += rows
    failed += errs
    for label, fn in (("Support Ticket", _fetch_tickets), ("Checklist", _fetch_checklist),
                      ("ERP Bill", _fetch_erp_bill), ("Gate In/Out", _fetch_gate), ("RFI", _fetch_rfi)):
        try:
            pending += fn()
        except tasks.mcp_client.NotConnected:
            raise
        except Exception as exc:  # noqa: BLE001 - one source failing must not hide the rest (APP.py:32823)
            failed.append(f"{label}: {str(exc)[:120]}")
    inactive = _inactive()
    holidays = _holidays()
    fmap = _followups()

    def doers(t):
        return {p.strip().upper() for p in str(t.get("doer_code") or "").split(",") if p.strip()}

    out = []
    for t in pending:
        tid = str(t.get("task_id") or "").strip()
        if not tid:
            continue
        ds = doers(t)
        if ds and ds <= inactive:                      # _pc_drop_inactive
            continue
        src = t["source_db"]
        native = src in PC_NATIVE_FOLLOWUP_DBS
        cur_stage = str(t.get("current_stage") or "").strip().upper()
        items = [] if native else list(fmap.get((src, tid), []))
        if items and cur_stage:
            items = [it for it in items if not it["stage"] or it["stage"].upper() == cur_stage]
            entered = _dt(t.get("stage_entered"))
            if entered:
                items = [it for it in items if not it["logged"] or it["logged"] >= entered]
        base = _dt(t.get("planned_end_time")) or _dt(t.get("first_planned"))
        promised = items[-1]["date"] if items else None
        if src == PC_CHECKLIST_DB:
            promised = None
        eff = base if native else (promised or base)
        if src == "mom" and promised and base and base > promised:
            eff = base
        if eff is not None and eff.date() < PC_MIN_DEADLINE:
            continue
        d_on = due_on(eff, holidays)
        if not (d_on and today >= d_on):
            continue
        if src == PC_CHECKLIST_DB:
            days = (today - eff.date()).days if eff.date() < today else 0
        else:
            days = (t_now - eff).days if eff < t_now else 0
        out.append({"ref": f"{src}|{tid}", "source_db": src, "task_id": tid,
                    "source": t.get("fms_name") or SOURCE_LABEL.get(src) or src,
                    "task": str(t.get("task_name") or "").strip()[:90] or "(no name)",
                    "stage": t.get("current_stage"), "doer_code": ",".join(sorted(ds)),
                    "doer_name": t.get("doer_name"), "deadline": eff, "first_planned": _dt(t.get("first_planned")),
                    "planned": base, "days_over": days, "followups": None if native else len(items),
                    "last_promise": promised})
    out.sort(key=lambda r: r["deadline"] or datetime.max)
    names = _names({c for r in out for c in r["doer_code"].split(",") if c})
    for r in out:
        if not r.get("doer_name"):
            r["doer_name"] = next((names[c] for c in r["doer_code"].split(",") if c in names), r["doer_code"] or "")
    data = {"as_of": t_now, "rows": out, "failed": failed, "holidays": holidays}
    with _lock:
        _cache.update(at=time.time(), data=data)
    return data


def _row_view(r):
    return {"ref": r["ref"], "source": r["source"], "task": r["task"], "stage": r["stage"] or None,
            "doer": r["doer_name"] or None, "deadline": r["deadline"].strftime("%d %b %Y %H:%M") if r["deadline"] else None,
            "days_over": r["days_over"], "followups_this_step": r["followups"]}


def _by_source(rows):
    by = {}
    for r in rows:
        by[r["source"]] = by.get(r["source"], 0) + 1
    return dict(sorted(by.items(), key=lambda kv: -kv[1]))


def desk_list(source="", doer="", limit=25):
    data = desk()
    rows = data["rows"]
    if source:
        s = source.strip().lower()
        rows = [r for r in rows if s in str(r["source"]).lower() or s == r["source_db"].lower()]
    if doer:
        d = doer.strip().lower()
        rows = [r for r in rows if d in str(r["doer_name"] or "").lower() or d.upper() in r["doer_code"].split(",")]
    limit = max(1, min(int(limit or 25), 60))
    return {"as_of": data["as_of"].strftime("%d %b %Y %H:%M"), "due_for_follow_up": len(rows),
            "by_source": _by_source(rows), "rows": [_row_view(r) for r in rows[:limit]],
            "not_listed": max(0, len(rows) - limit),
            "notes": ["Master PC desk: overdue tasks whose follow-up is due today (from the first working day "
                      "after the deadline), most overdue first. Use the ref with prepare_pc_followup."],
            **({"sources_failed": data["failed"]} if data["failed"] else {})}


# ── propose a follow-up ─────────────────────────────────────────────────────
def _parse_ref(ref):
    src, _, tid = str(ref or "").strip().partition("|")
    src, tid = src.strip(), tid.strip()
    if not src or not tid:
        raise tasks.ScopeError("Give the task ref as shown in the desk list, e.g. 'fms_purchase_26|123'.")
    if not re.fullmatch(r"\d{1,20}", tid):
        raise tasks.ScopeError(f"'{tid}' is not a task id.")
    if src not in VIRTUAL and not _IDENT.match(src):
        raise tasks.ScopeError(f"'{src}' is not a desk source.")
    return src, tid


def _parse_next(s):
    s = str(s or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(second=0)
        except ValueError:
            continue
    raise tasks.ScopeError("Give the next follow-up date AND time as YYYY-MM-DD HH:MM (the portal asks for both).")


def prepare_followup(scope, phone, ref, next_datetime="", remark=""):
    code = desk_code(scope)
    if not code:
        raise tasks.ScopeError("Only the PC (follow-up desk) can update tasks — you have view-only access.")
    src, tid = _parse_ref(ref)
    data = desk()
    row = next((r for r in data["rows"] if r["source_db"] == src and r["task_id"] == tid), None)
    if not row:
        raise tasks.ScopeError(f"Task {src}|{tid} is not on the Master PC desk today (not pending, or its "
                               f"follow-up is not due yet: a task is followed up from the first working day "
                               f"after its deadline).")
    now = tasks.now().replace(tzinfo=None)
    remark = re.sub(r"\s+", " ", str(remark or "")).strip()[:1000]
    if src == PC_CHECKLIST_DB:
        nxt = None                                    # a checklist follow-up carries no date (APP.py:35530)
    else:
        nxt = _parse_next(next_datetime)
        if nxt.date() < now.date():                   # submit_task_mpc_V2
            raise tasks.ScopeError("Next date cannot be in the past.")
        floor = [(d, why) for d, why in ((row["last_promise"], "the last follow-up date"),
                                         (row["first_planned"], "the original deadline"),
                                         (row["planned"], "the current deadline")) if d]
        if floor:
            mn, why = max(floor, key=lambda x: x[0])
            if nxt <= mn:
                raise tasks.ScopeError(f"The follow-up date must be later than {why} ({mn:%d/%m/%Y %H:%M}).")
    rev = f"R{(row['followups'] or 0) + 1}" if src not in PC_NATIVE_FOLLOWUP_DBS else "the next revision"
    summary = (f"Log PC follow-up {rev} on {row['source']} #{tid} — {row['task'][:70]}"
               f"{' (' + str(row['stage']) + ')' if row['stage'] else ''}, doer {row['doer_name'] or '-'}, "
               f"deadline {row['deadline']:%d %b %Y %H:%M}. "
               + ("It records that the follow-up was done now (a checklist follow-up has no date)."
                  if nxt is None else f"Next date: {nxt:%d %b %Y %H:%M}.")
               + (f" Remark: {remark}" if remark else ""))
    params = {"source_db": src, "task_id": tid, "next": nxt.strftime("%Y-%m-%d %H:%M") if nxt else "",
              "remark": remark}
    return features.propose(phone, NAME, "followup", params, summary, code)


# ── the confirmed write: _pc_log_revision (APP.py:35580) ────────────────────
_SQL_NOW = object()


def _cols(cur, db, table):
    cur.execute("SELECT COLUMN_NAME, CHARACTER_MAXIMUM_LENGTH AS n FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s", (db, table))
    return {r["COLUMN_NAME"]: r.get("n") for r in cur.fetchall()}


def _insert_known(cur, db, table, values):
    """APP.py:35554 _pc_insert_known_cols: only the columns the table has,
    text cut to the column length. Column names come from INFORMATION_SCHEMA
    and must be keys of `values` (fixed in this module)."""
    have = _cols(cur, db, table)
    cols = [c for c in values if c in have]
    if not cols:
        return False

    def fit(c):
        v, n = values[c], have[c]
        return v[:n] if (isinstance(v, str) and n and len(v) > n) else v
    marks = ["NOW()" if values[c] is _SQL_NOW else "%s" for c in cols]
    params = [fit(c) for c in cols if values[c] is not _SQL_NOW]
    cur.execute(f"INSERT INTO `{db}`.`{table}` ({', '.join(f'`{c}`' for c in cols)}) VALUES ({', '.join(marks)})",
                tuple(params))
    return True


def _known_fms(cur, db):
    """The schema must be one discovery finds (tasks table, not excluded)."""
    if not _db_ok(db):
        return False
    cur.execute("SELECT 1 FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'tasks'", (db,))
    return cur.fetchone() is not None


def _stage_entered_sql(cur, db):
    """APP.py:5135 _pc_stage_entered_sql for `tasks` rows."""
    have = set(_cols(cur, db, "task_updates"))
    if not {"task_id", "to_stage", "actual_time"} <= have:
        return "NULL"
    ci = lambda x: f"CONVERT({x} USING utf8mb4) COLLATE utf8mb4_general_ci"  # noqa: E731  (_em_ci)
    return (f"(SELECT MAX(su.actual_time) FROM `{db}`.task_updates su WHERE su.task_id = `tasks`.`task_id` "
            f"AND {ci('su.to_stage')} = {ci('`tasks`.`current_stage`')})")


def _display_name(cur, db, task_id, raw):
    """The name the portal stored with this task's / schema's follow-ups
    (get_fms_display_name), else the row's fms_name, else the schema."""
    cur.execute(f"SELECT fms_name FROM {PC_FOLLOWUP} WHERE source_db = %s AND task_id = %s "
                f"AND COALESCE(fms_name, '') <> '' ORDER BY id DESC LIMIT 1", (db, str(task_id)))
    r = cur.fetchone()
    if not r:
        cur.execute(f"SELECT fms_name FROM {PC_FOLLOWUP} WHERE source_db = %s AND COALESCE(fms_name, '') <> '' "
                    f"ORDER BY id DESC LIMIT 1", (db,))
        r = cur.fetchone()
    return (r or {}).get("fms_name") or (str(raw).strip() if raw else "") or db


def _fmt(d):
    return d.strftime("%d/%m/%Y %H:%M")


def _native_write(cur, src, tid, remark, next_dt, emp_code, now):
    """APP.py:32199 _pc_native_followup_count + :32239 _pc_native_followup_write."""
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    flat = remark.replace(",", ";")
    if src == PC_GATE_DB:
        cur.execute("SELECT (SELECT p.pc_follow_up FROM gate_in_out.gate_in_out_pending p "
                    "WHERE p.task_id = g.task_id AND p.is_view = 1 ORDER BY p.id DESC LIMIT 1) AS pc_follow_up "
                    "FROM gate_in_out.gate_in_out g WHERE g.task_id = %s", (tid,))
        r = cur.fetchone() or {}
        cnt = len([x for x in str(r.get("pc_follow_up") or "").split(",") if x.strip()])
        rev = f"R{cnt + 1}"
        cur.execute("""SELECT p.pending_link, p.pc_follow_up, p.pc_follow_up_by, p.pc_follow_up_time
                         FROM gate_in_out.gate_in_out_pending p
                         JOIN (SELECT task_id, MAX(id) AS max_id FROM gate_in_out.gate_in_out_pending
                                WHERE is_view = 1 GROUP BY task_id) latest ON p.id = latest.max_id
                        WHERE p.task_id = %s AND p.is_view = 1""", (tid,))
        p = cur.fetchone() or {}
        link = p.get("pending_link") or ""
        cur.execute("SELECT pc_followup_history FROM gate_in_out.gate_in_out WHERE task_id = %s", (tid,))
        raw = (cur.fetchone() or {}).get("pc_followup_history")
        try:
            hist = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except Exception:  # noqa: BLE001
            hist = None
        if not isinstance(hist, list):
            hist = []
        hist.append({"link": link, "description": LINK_WISE_DESCRIPTION.get(link.lower().replace("-", "")) if link else None,
                     "note": remark, "by": emp_code, "time": now_str,
                     "next": next_dt.strftime("%Y-%m-%d %H:%M:%S"), "revision": rev})
        cur.execute("UPDATE gate_in_out.gate_in_out SET pc_followup_history = %s WHERE task_id = %s",
                    (json.dumps(hist), tid))

        def app_(existing, val):
            existing = str(existing or "").strip()
            return f"{existing}, {val}" if existing else val
        new_follow = app_(p.get("pc_follow_up"), flat)
        cur.execute("""UPDATE gate_in_out.gate_in_out_pending
                          SET pc_follow_up=%s, pc_follow_up_by=%s, pc_follow_up_time=%s, pc_follow_up_count=%s
                        WHERE task_id=%s AND is_view = 1""",
                    (new_follow, app_(p.get("pc_follow_up_by"), emp_code), app_(p.get("pc_follow_up_time"), now_str),
                     len([x for x in new_follow.split(",") if x.strip()]), tid))
        label = "Gate In/Out"
    else:
        cur.execute("SELECT pc_followup_history FROM rfi.rfi WHERE id = %s", (tid,))
        raw = (cur.fetchone() or {}).get("pc_followup_history")
        try:
            hist = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except Exception:  # noqa: BLE001
            hist = None
        rev = f"R{(len(hist) if isinstance(hist, list) else 0) + 1}"
        cur.execute("SELECT CASE WHEN link2 IS NULL THEN 'LINK2' ELSE 'LINK3' END AS link FROM rfi.rfi WHERE id = %s",
                    (tid,))
        link = (cur.fetchone() or {}).get("link") or ""
        entry = json.dumps({"link": link, "by": emp_code, "remark": remark, "time": now_str,
                            "next": next_dt.strftime("%Y-%m-%d %H:%M:%S"), "revision": rev})
        cur.execute("""UPDATE rfi.rfi
                          SET pc_followup_history = CASE WHEN pc_followup_history IS NULL OR pc_followup_history = ''
                                                         THEN JSON_ARRAY(%s)
                                                         ELSE JSON_ARRAY_APPEND(pc_followup_history, '$', %s) END,
                              pc_followup_count = IFNULL(pc_followup_count, 0) + 1
                        WHERE id = %s""", (entry, entry, tid))
        cur.execute("SELECT id FROM rfi.pc_followup_rfi WHERE rfi_id = %s", (tid,))
        if cur.fetchone():
            cur.execute("""UPDATE rfi.pc_followup_rfi
                              SET followup_by = LEFT(CONCAT_WS(', ', followup_by, %s), 50),
                                  followup_remark = CONCAT_WS(', ', followup_remark, %s),
                                  followup_datetime = %s, followup_count = IFNULL(followup_count, 0) + 1
                            WHERE rfi_id = %s""", (emp_code, flat, now_str, tid))
        else:
            cur.execute("""INSERT INTO rfi.pc_followup_rfi
                               (rfi_id, tower_in_charge, check_datetime, plot, project, tower_id, location_details,
                                level_of_structure, departments, related_to, pending_link, pc_followup_link,
                                followup_by, followup_remark, followup_datetime, followup_count, created_at)
                           SELECT r.id, r.tower_in_charge, r.check_datetime, r.plot, r.project, r.tower_id,
                                  r.location_details, r.level_of_structure, r.departments, r.related_to,
                                  CASE WHEN r.link2 IS NULL THEN 'LINK2' ELSE 'LINK3' END, %s, %s, %s, %s, 1, NOW()
                             FROM rfi.rfi r WHERE r.id = %s""", (link, emp_code, flat, now_str, tid))
        label = "RFI"
    return (f"✅ Revision {rev} logged for {label} #{tid}{f' · {link}' if link else ''}. "
            f"Next: {next_dt:%d/%m/%Y %H:%M}")


def log_revision(cur, src, tid, next_dt, emp_code, remark, holidays):
    """_pc_log_revision on the caller's transaction. Returns the success text;
    raises writes.WriteError for every refusal (the transaction rolls back)."""
    import writes
    now = tasks.now().replace(tzinfo=None, microsecond=0)
    if src not in VIRTUAL and not _known_fms(cur, src):
        raise writes.WriteError(f"Invalid source database: '{src}'.")
    tid_val = int(tid)
    if src in PC_NATIVE_FOLLOWUP_DBS:
        return _native_write(cur, src, tid_val, remark, next_dt, emp_code, now)

    is_support, is_checklist, is_erp = src == PC_SUPPORT_TICKET_DB, src == PC_CHECKLIST_DB, src == PC_ERP_BILL_DB
    cols = set()
    if is_checklist:
        next_dt = now
        cur.execute("""SELECT id AS task_id, task_name, NULL AS from_stage, CONCAT('Freq ', frequency) AS current_stage,
                              dates AS planned_end_time, dates AS first_planned, dates AS created_at,
                              EMP_ID AS actual_emp_code, NULL AS hod_emp_code, NULL AS stage_entered, frequency AS _freq
                         FROM alcove_checklist.checklist_data WHERE id = %s AND actual_date IS NULL""", (tid_val,))
        snap = cur.fetchone()
        fms_name = "Checklist"
        if snap:
            cur.execute("""SELECT 1 FROM alcove_checklist.checklist_data
                            WHERE EMP_ID <=> %s AND task_name <=> %s AND frequency <=> %s
                              AND dates > %s AND dates <= NOW() LIMIT 1""",
                        (snap.get("actual_emp_code"), snap.get("task_name"), snap.get("_freq"), snap.get("planned_end_time")))
            if cur.fetchone():
                raise writes.WriteError(f"Checklist Task #{tid} has a newer repetition; follow up on the latest one.")
    elif is_support:
        cur.execute("""SELECT id AS task_id, task_name, NULL AS from_stage, status AS current_stage,
                              COALESCE(new_complete_date, complete_date) AS planned_end_time,
                              COALESCE(new_complete_date, complete_date) AS first_planned,
                              submitted_date AS created_at,
                              CASE WHEN status IN ('Revision', 'Re-Open') THEN action_time END AS stage_entered,
                              solver_emp_code AS actual_emp_code, NULL AS hod_emp_code
                         FROM alcovedb_2024.support_tickets WHERE id = %s""", (tid_val,))
        snap = cur.fetchone()
        fms_name = "Support Ticket"
    elif is_erp:
        cur.execute(f"""SELECT t.transaction_id AS task_id, {_PC_ERP_BILL_TASK_NAME} AS task_name, NULL AS from_stage,
                               t.to_user_category AS current_stage, t.planned_time AS planned_end_time,
                               t.planned_time AS first_planned, t.tdate AS created_at, NULL AS stage_entered,
                               t.actual_emp_code AS actual_emp_code, NULL AS hod_emp_code
                          FROM bill_erp_data.task_updates t WHERE t.transaction_id = %s AND {PC_ERP_BILL_PENDING}""",
                    (tid_val,))
        snap = cur.fetchone()
        fms_name = "ERP Bill"
    else:
        cols = set(_cols(cur, src, "tasks"))
        planned_e, first_e, created_e = _deadline_exprs(src, cols)
        code_col, hod_col = _pick(cols, *_WRITE_DOER_COLS), _pick(cols, *_HOD_COLS)
        hod_e = (f"alcovedb_2024.emp_hod(`{HOD_LIVE_TASKS[src.lower()]}`)" if src.lower() in HOD_LIVE_TASKS
                 else (f"`{hod_col}`" if hod_col else "NULL"))
        name_e = "`task_name`" if "task_name" in cols else _label_expr(src, cols)
        entered_e = _stage_entered_sql(cur, src) if "current_stage" in cols else "NULL"
        cur.execute(f"""SELECT task_id, {name_e} AS task_name,
                               {'`from_stage`' if 'from_stage' in cols else 'NULL'} AS from_stage,
                               {'`current_stage`' if 'current_stage' in cols else 'NULL'} AS current_stage,
                               {planned_e} AS planned_end_time, {first_e} AS first_planned, {created_e} AS created_at,
                               {'`fms_name`' if 'fms_name' in cols else 'NULL'} AS fms_name,
                               {f'`{code_col}`' if code_col else 'NULL'} AS actual_emp_code,
                               {hod_e} AS hod_emp_code, {entered_e} AS stage_entered
                          FROM `{src}`.`tasks` WHERE task_id = %s{' AND is_view = 1' if 'is_view' in cols else ''}""",
                    (tid_val,))
        snap = cur.fetchone()
        fms_name = _display_name(cur, src, tid, (snap or {}).get("fms_name")) if snap else ""
    if not snap:
        raise writes.WriteError(f"Task #{tid} not found in '{src}'.")

    # desk day: only Master PC desk tasks may be followed up (owner, 04-Dec-2026)
    deadline = _dt(snap.get("planned_end_time")) or _dt(snap.get("first_planned"))
    d_on = due_on(deadline, holidays)
    if d_on and now.date() < d_on:
        raise writes.WriteError(f"Task #{tid} is not on the Master PC desk yet: its deadline is {_fmt(deadline)}, "
                                f"so it can be followed up from {d_on:%d/%m/%Y}.")
    # the next date must be later than the last follow-up and both deadlines
    if not is_checklist:
        cur.execute(f"SELECT MAX(followup_date) AS last_fu FROM {PC_FOLLOWUP} "
                    f"WHERE source_db = %s AND task_id = %s AND is_view = 1", (src, str(tid)))
        last_fu = _dt((cur.fetchone() or {}).get("last_fu"))
        floor = [(d, why) for d, why in ((last_fu, "the last follow-up date"),
                                         (_dt(snap.get("first_planned")), "the original deadline"),
                                         (deadline, "the current deadline")) if d]
        if floor:
            mn, why = max(floor, key=lambda x: x[0])
            if next_dt <= mn:
                raise writes.WriteError(f"Task #{tid}: the follow-up date must be later than {why} ({_fmt(mn)}).")

    entered = _dt(snap.get("stage_entered"))
    cur.execute(f"""SELECT COUNT(CASE WHEN (current_stage IS NULL OR current_stage = ''
                                            OR UPPER(TRIM(current_stage)) = UPPER(TRIM(%s)))
                                       AND (%s IS NULL OR created_at IS NULL OR created_at >= %s)
                                      THEN 1 END) AS cnt,
                           MIN(first_pending_date) AS fp
                      FROM {PC_FOLLOWUP} WHERE source_db = %s AND task_id = %s AND is_view = 1""",
                (str(snap.get("current_stage") or ""), entered, entered, src, str(tid)))
    agg = cur.fetchone() or {}
    cnt = int(agg.get("cnt") or 0)
    cur.execute(f"SELECT COALESCE(MAX(followup_no), 0) AS mx FROM {PC_FOLLOWUP} WHERE source_db = %s AND task_id = %s",
                (src, str(tid)))
    max_no = int((cur.fetchone() or {}).get("mx") or 0)
    first_pending = _dt(agg.get("fp")) or _dt(snap.get("created_at")) or _dt(snap.get("first_planned"))
    rev_no, rev_label = max(cnt, max_no) + 1, f"R{cnt + 1}"
    try:
        cur.execute(f"""INSERT INTO {PC_FOLLOWUP}
                            (source_db, task_id, fms_name, task_name, current_stage, doer_emp_code, hod_emp_code,
                             first_pending_date, followup_no, followup_date, remark, pc_emp_code)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (src, str(tid), fms_name, snap.get("task_name"), snap.get("current_stage"),
                     snap.get("actual_emp_code"), snap.get("hod_emp_code"), first_pending, rev_no, next_dt,
                     remark, emp_code))
    except Exception as exc:  # noqa: BLE001
        if (exc.args[0] if getattr(exc, "args", None) else None) == 1062:
            raise writes.WriteError(f"Someone logged revision {rev_label} for Task #{tid} a moment ago. "
                                    f"Ask for the desk list again and retry.")
        raise

    notes = []
    if cols:                                                   # an FMS `tasks` row
        sets, params = [], []
        if "planned_end_time" in cols:
            if "1st_planned_end_time" in cols:
                sets.append("`1st_planned_end_time` = COALESCE(`1st_planned_end_time`, `planned_end_time`)")
            sets.append("`planned_end_time` = %s")
            params.append(next_dt)
        elif "revision_date" in cols:                          # MOM keeps its deadline in revision_date
            sets.append("`revision_date` = %s")
            params.append(next_dt.date())
        if sets and "pc_update_stage" in cols:
            sets.append("`pc_update_stage` = %s")
            params.append(rev_label)
        if sets:
            where = ["task_id = %s"]
            params.append(tid_val)
            if "current_stage" in cols:
                where.append("current_stage <=> %s")
                params.append(snap.get("current_stage"))
            if "is_view" in cols:
                where.append("is_view = 1")
            cur.execute(f"UPDATE `{src}`.`tasks` SET {', '.join(sets)} WHERE {' AND '.join(where)}", tuple(params))
        doer = snap.get("actual_emp_code")
        pc_row = {
            "task_id": snap["task_id"], "task_name": snap.get("task_name"), "fms_name": fms_name,
            "from_stage": snap.get("from_stage"), "current_stage": snap.get("current_stage"),
            "followup_stage": snap.get("current_stage"), "planned_end_time": snap.get("planned_end_time"),
            "1st_planned_end_time": snap.get("first_planned") or snap.get("planned_end_time"),
            "next_planned_end_time": next_dt, "followup_no": rev_no, "followup_date": next_dt,
            "pc_update_stage": rev_label, "update_type": rev_label, "remark": remark,
            "emp_id": doer, "actual_emp_code": doer, "actual_emp_id": doer,
            "hod_emp_code": snap.get("hod_emp_code"), "pc_emp_code": emp_code,
            "updated_by": emp_code, "updated_at": _SQL_NOW}
        tu_row = {
            "task_id": snap["task_id"], "task_name": snap.get("task_name"), "fms_name": fms_name,
            "update_type": rev_label, "pc_update_stage": rev_label, "remark": remark,
            "next_planned_end_time": next_dt, "updated_by": emp_code, "updated_at": _SQL_NOW}
        for table, row in (("pc_updates", pc_row), ("task_updates", tu_row)):
            try:
                if not _insert_known(cur, src, table, row):
                    notes.append(f"{table} not in this FMS")
            except Exception as exc:  # noqa: BLE001 - the portal logs and goes on
                log.warning("pc_desk %s insert %s #%s: %s", table, src, tid, exc)
                notes.append(f"{table} not logged")
    if is_checklist:
        return f"✅ Follow-up {rev_label} done for Checklist Task #{tid} at {_fmt(next_dt)}."
    return (f"✅ Revision {rev_label} logged for Task #{tid}. Next: {_fmt(next_dt)}"
            + (f" ({'; '.join(notes)})" if notes else ""))


def _followup(params, actor, phone):
    import writes
    actor = str(actor or "").strip().upper()
    if actor not in DESK:                                     # is_pc_followup_desk, re-checked
        return "Not saved: only the PC (follow-up desk) can update tasks."
    src, tid = _parse_ref(f"{params.get('source_db')}|{params.get('task_id')}")
    remark = str(params.get("remark") or "")[:1000]
    if src == PC_CHECKLIST_DB:
        nxt = tasks.now().replace(tzinfo=None, microsecond=0)
    else:
        nxt = _parse_next(params.get("next"))
        if nxt.date() < tasks.now().date():
            return "Not saved: next date cannot be in the past."
    holidays = _holidays()
    with writes.tx() as cur:
        msg = log_revision(cur, src, tid, nxt, actor, remark, holidays)
    with _lock:                                               # _pc_followups_invalidate
        _cache.update(at=0.0, data=None)
    return msg


# ── the morning list job ────────────────────────────────────────────────────
def _flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def morning_when(now):
    """09:30 IST, Monday to Saturday (holidays are skipped in the run)."""
    return _flag("PC_MORNING_LIST") and now.weekday() != 6 and now.hour == 9 and now.minute == 30


def morning_text(data, name=""):
    rows = data["rows"]
    lines = [f"Good morning{(' ' + name.split()[0]) if name else ''}. Master PC desk, {data['as_of']:%d %b %Y}: "
             f"{len(rows)} task(s) due for follow-up today."]
    for src, n in _by_source(rows).items():
        lines.append(f"• {src}: {n}")
    if rows:
        lines.append("Most overdue:")
        for r in rows[:10]:
            lines.append(f"- {r['ref']} {r['task'][:50]} · {r['doer_name'] or '-'} · {r['days_over']}d over")
    if data["failed"]:
        lines.append(f"(Not read: {', '.join(f.split(':')[0] for f in data['failed'])})")
    lines.append("Reply 'PC desk' for the list, or 'follow up <ref> to <date time>'.")
    return "\n".join(lines)


def morning_run(now):
    import actions
    if not _flag("PC_MORNING_LIST"):
        return
    if now.date() in _holidays():
        return
    data = desk(force=True)
    for code in sorted(DESK):
        emp = actions.employee(code)
        if emp and emp.get("wa"):
            actions.notify(emp, morning_text(data, emp.get("name", "")), f"pc_morning:{now:%Y-%m-%d}:{code}")


# ── plug-in contract ────────────────────────────────────────────────────────
TOOLS = [
    {"name": "pc_desk_list", "who": lambda s: bool(s.all_access or _is_desk(s)),
     "description": "The asker's Master PC desk (PC follow-up desk only): overdue tasks of every doer whose "
                    "follow-up is due today, by source (FMS, Support Ticket, Checklist, ERP Bill, Gate In/Out, "
                    "RFI, MOM), most overdue first, with refs. Filter by source or doer.",
     "input_schema": {"type": "object", "properties": {
         "source": {"type": "string", "description": "Part of a source / FMS name, e.g. 'checklist', 'purchase'."},
         "doer": {"type": "string", "description": "Part of the doer's name, or an employee code."},
         "limit": {"type": "integer", "description": "Rows to list (default 25, max 60)."}},
         "additionalProperties": False}},
    {"name": "prepare_pc_followup", "who": _is_desk,
     "description": "PC follow-up desk only: log the next follow-up (revision R1, R2 ...) on a desk task and move "
                    "its deadline to the new date-time, as the portal's follow-up box does. Needs the ref from "
                    "pc_desk_list and the next date AND time (a checklist follow-up needs no date). The asker must "
                    "confirm with YES.",
     "input_schema": {"type": "object", "properties": {
         "ref": {"type": "string", "description": "Task ref from pc_desk_list, e.g. 'fms_purchase_26|123'."},
         "next_datetime": {"type": "string", "description": "Next follow-up date and time, YYYY-MM-DD HH:MM."},
         "remark": {"type": "string", "description": "Optional reason / note."}},
         "required": ["ref"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "pc_desk_list" and scope.all_access:
        return desk_list(args.get("source", ""), args.get("doer", ""), args.get("limit") or 25)
    if not _is_desk(scope):
        raise tasks.ScopeError("Only the PC (follow-up desk) has the Master PC desk.")
    if name == "pc_desk_list":
        return desk_list(args.get("source", ""), args.get("doer", ""), args.get("limit") or 25)
    if name == "prepare_pc_followup":
        return prepare_followup(scope, phone, args.get("ref"), args.get("next_datetime", ""), args.get("remark", ""))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {"followup": _followup}
JOBS = [features.Job("pc_morning_list", morning_when, morning_run)]
