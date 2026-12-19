"""Hand a leaver's pending work to another employee, across every database.

    python transfer_employee_tasks.py --from AR002159 --to AR000326           # preview
    python transfer_employee_tasks.py --from AR002159 --to AR000326 --apply   # write
    ... --keep-active    # FROM is not leaving: move the tasks, keep their login
    ... --move-reportees # also make TO the HOD / Reporting Doer of FROM's team

Credentials come from the environment (MYSQL_HOST / MYSQL_USER /
MYSQL_PASSWORD) or a .env next to this file, the same way APP.py reads them.
From the repo root:
    sops exec-env master.env.enc "python 'New Intrasite V2/transfer_employee_tasks.py' --from ... --to ..."

What it changes (one transaction; any error rolls everything back):
  * every table, in every schema, that has a `status` column and one of the
    doer / HOD / solver code columns in CODE_COLS. Only rows that are still
    open count: status in OPEN_STATUSES, current_stage not 'Completed', and
    is_view = 1 where those columns exist.
      - code column = FROM       -> TO (names are read from employee_master)
      - FROM inside a CSV pool   -> TO (or just dropped if TO is already there)
  * tables with no `status` column whose open rule is known (OPEN_RULES):
    the checklist - open checklist_data rows (no actual_date yet) and the
    recurring checklist_data_formate rows that generate the future ones.
  * with --move-reportees: active employees whose HOD_ID / Reporting_DOER_id
    is FROM get TO instead (always listed, even without the flag).
  * employee_master.STATUS = 'INACTIVE' for FROM, and their open session is
    ended, the same as Revoke on /hr/employee_management (skipped with
    --keep-active).

What it only reports: matches in tables with no `status` column (masters,
config), in log / history tables, and values it cannot parse as a code or a
CSV pool. Those need a person to look at them.
"""
import argparse
import os
import secrets
import sys

import pymysql

SYSTEM_SCHEMAS = {"mysql", "sys", "information_schema", "performance_schema", "logging"}
# Read-only archives: every task was copied into an FMS Engine schema, so a
# handover there would rewrite history and never reach the live task.
# Consolidated Budget Actual Sangam -> fms_ba_sangam
# (sql/fms_engine/17_ba_sangam_migrate.sql); Triveni (BAT) -> fms_ba_triveni
# (sql/fms_engine/17_ba_triveni_migrate.sql).
ARCHIVE_SCHEMAS = {"fms_con_sangamtask_bas", "fms_con_sangam_bas", "fms_con_sangamparallel_bas",
                   "fms_con_sangamtask", "fms_con_sangam", "fms_con_sangamparallel",
                   "fms_con_trivenitask_bat", "fms_con_triveni_bat", "fms_con_triveniparallel_bat",
                   # Consolidated Budget Actual Triveni Mall -> fms_ba_triveni_mall
                   # (sql/fms_engine/17_ba_triveni_mall_migrate.sql).
                   "fms_triveni_task", "fms_triveni_main",
                   # Consolidated Budget Actual Duets -> fms_ba_duets, The Curve ->
                   # fms_ba_curve (sql/fms_engine/17_ba_duets_migrate.sql,
                   # 17_ba_curve_migrate.sql).
                   "fms_con_duetstask_bad", "fms_con_duets_bad", "fms_con_duetsparallel_bad",
                   "fms_con_curvetask_bad", "fms_con_curve_bad", "fms_con_curveparallel_bad",
                   "fms_curve_task", "fms_curve_main", "fms_curve_parallel"}
SKIP_TABLE_WORDS = ("log", "history", "audit", "backup", "_bak", "archive", "followup",
                    "zz_migration",   # frozen migration snapshots, not live work
                    "leave_")         # a leaver's own leave requests are not work to hand over
# Single tables that are no longer live work (reported, never rewritten):
# the HR Exit FMS's old request table - since 02-Nov-2026 the exits run on
# the FMS Engine (fms_exit_process_annex.tasks); exit_requests.employee_code is
# the LEAVER, not a doer, and must never be handed over.
FROZEN_TABLES = {("fms_exit_process_annex", "exit_requests")}

# The HOD of these tables is no longer stored: it is the CURRENT doer's HOD_ID,
# read live as alcovedb_2024.emp_hod(<doer col>)
# (employee_detail_cleanup_audit/8_hod_columns_to_derive.csv; same data as
# APP.py's HOD_LIVE_COLUMNS). Moving the doer moves the HOD with it, so the
# stale stored HOD column is neither rewritten nor reported here.
# (schema, table) -> (hod column, doer code column)
HOD_LIVE_COLUMNS = {
    ("alcove_milap_db", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("alcove_milap_db", "update_query"): ("hod_emp_code", "actual_emp_code"),
    ("alcove_milap_db", "vendor_query_requests"): ("hod_emp_code", "actual_emp_id"),
    ("dochandover", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("dochandover", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_amendment_requisition_all_project", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_amendment_requisition_all_project", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_amendment_requisition_new_kolkata", "pc_updates"): ("hod_emp_id", "actual_emp_id"),
    ("fms_amendment_requisition_new_kolkata", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_boq_estimation_26", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_budget_new", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    # FMS Engine (budget_new_releases_fms) never writes hod_emp_code.
    ("fms_budget_new", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_curve_bad", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_curve_bad", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_curveparallel_bad", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_curveparallel_bad", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_curvetask_bad", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_curvetask_bad", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_duets_bad", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_duets_bad", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_duetsparallel_bad", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_duetsparallel_bad", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_duetstask_bad", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_duetstask_bad", "tasks"): ("hod_emp_code", "actual_emp_code"),
    # FMS Engine ba_sangam: one schema; the fms_con_sangam* rows below are the archive.
    ("fms_ba_sangam", "pc_updates"): ("hod_id", "actual_emp_id"),
    ("fms_ba_sangam", "tasks"): ("hod_id", "actual_emp_id"),
    # FMS Engine ba_triveni: one schema; the fms_con_triveni*_bat rows below are the archive.
    ("fms_ba_triveni", "pc_updates"): ("hod_id", "actual_emp_id"),
    ("fms_ba_triveni", "tasks"): ("hod_id", "actual_emp_id"),
    # FMS Engine ba_triveni_mall: one schema; the fms_triveni_task / _main rows below are the archive.
    ("fms_ba_triveni_mall", "pc_updates"): ("hod_id", "actual_emp_id"),
    ("fms_ba_triveni_mall", "tasks"): ("hod_id", "actual_emp_id"),
    # FMS Engine ba_duets / ba_curve: one schema each; the fms_con_duets*_bad /
    # fms_con_curve*_bad / fms_curve_* rows below are the archive.
    ("fms_ba_duets", "pc_updates"): ("hod_id", "actual_emp_id"),
    ("fms_ba_duets", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_ba_curve", "pc_updates"): ("hod_id", "actual_emp_id"),
    ("fms_ba_curve", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_con_sangam", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_sangam", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_con_sangam_bas", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_sangam_bas", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_sangamparallel", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_sangamparallel", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_sangamparallel_bas", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_sangamparallel_bas", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_sangamtask", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_sangamtask", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_con_sangamtask_bas", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_sangamtask_bas", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_triveni_bat", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_triveni_bat", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_triveniparallel_bat", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_triveniparallel_bat", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_trivenitask_bat", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_con_trivenitask_bat", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_contractor_finalization_process", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_curve_main", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_curve_main", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_curve_parallel", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_curve_parallel", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_curve_task", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_curve_task", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_emergency_work", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_new_contractor_registration", "pc_updates"): ("hod_emp_id", "actual_emp_id"),
    ("fms_new_contractor_registration", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_new_contractor_registration_2026", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_new_vendor_registration_2026", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_new_vendor_registration_2026", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_overhead_details_sangam", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_overhead_details_sangam", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_petty_cash", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_petty_cash_2026", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_purchase_26", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_purchase_26", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fms_triveni_cam_petty_cash", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_triveni_cam_petty_cash", "tasks"): ("hod_id", "actual_emp_id"),
    ("fms_triveni_main", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_triveni_task", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_triveni_task", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("fmsgui_test", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fmsgui_test", "tasks"): ("hod_id", "actual_emp_id"),
    ("form_12bb", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("form_12bb", "tasks"): ("hod_id", "actual_emp_id"),
    ("group_d_civil", "individual_scores"): ("hod_emp_code", "emp_code"),
    ("group_d_electrical_mep", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("group_d_finishing", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("group_d_fire", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("group_d_horticulture", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("group_d_phe", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("group_d_pm", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("group_d_pm_variable", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("group_d_qc", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("group_d_security_scoring", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("grp_d_scaffolding", "individual_scores"): ("hod_emp_id", "emp_id"),
    ("help_slip", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("hr_joining_fms", "pc_updates"): ("hod_id", "actual_emp_id"),
    ("hr_joining_fms", "tasks"): ("hod_id", "actual_emp_id"),
    # FMS Engine hr_exit_process: the engine never writes hod_id.
    ("fms_exit_process_annex", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("fms_exit_process_annex", "tasks"): ("hod_id", "actual_emp_id"),
    # FMS Engine (labour_material_modification_merge on _db1) never writes
    # hod_emp_code; the HOD is the doer's, read live.
    ("labour_material_modification_merge_db1", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("labour_material_modification_merge_db1", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("new_task_creation_fms", "pc_updates"): ("hod_id", "actual_emp_id"),
    ("new_task_creation_fms", "tasks"): ("hod_id", "actual_emp_id"),
    ("process_change_request_form", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("process_change_request_form", "tasks"): ("hod_id", "actual_emp_id"),
    # FMS Engine (sales_booking_home_loan_fms) never writes hod_id; the trigger's
    # P1 rows stamp the doer herself. (Walk-In / Home Loan keep a stored approver.)
    ("sales_booking_home_loan_fms", "pc_updates"): ("hod_id", "actual_emp_id"),
    ("sales_booking_home_loan_fms", "tasks"): ("hod_id", "actual_emp_id"),
    ("sales_agreement_fms", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("sales_agreement_fms", "tasks"): ("hod_id", "actual_emp_id"),
    ("sales_collection_fms", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
    ("sales_collection_fms", "tasks"): ("hod_emp_code", "actual_emp_code"),
    ("survey", "tasks"): ("hod_emp_code", "emp_id"),
    ("vendor_registration", "pc_updates"): ("hod_emp_code", "actual_emp_code"),
}

CODE_COLS = (
    "actual_emp_code",
    "actual_emp_id",
    "emp_code",
    "employee_code",
    "allocate_emp_code",
    "allocate_emp_id",
    "solver_emp_code",
    "doer_emp_code",
    "doer_code",
    "assigned_emp_code",
    "hod_emp_code",
    "hod_id",
)
# Live-work tables with no `status` column: (code column, open-row condition).
# The checklist (owner 19-Dec-2026, after the Debojyoti -> Abhishek handover had
# to move 78 checklist rows and 32 format rows by hand): a checklist_data row is
# open until it gets an actual_date; checklist_data_formate holds the recurring
# items the future rows are generated from, so all of them move.
OPEN_RULES = {
    ("alcove_checklist", "checklist_data"): ("emp_id", "`actual_date` IS NULL"),
    ("alcove_checklist", "checklist_data_formate"): ("emp_id", "1=1"),
}
# Employee_Master columns that make someone a person's HOD / Reporting Doer.
REPORTEE_COLS = ("HOD_ID", "Reporting_DOER_id")

OPEN_STATUSES = ("pending", "revision", "re-open", "reopen", "hold", "in progress", "open")
TEXT_TYPES = {"char", "varchar", "text", "tinytext", "mediumtext", "longtext"}


def _load_dotenv():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


def q(name):
    return "`" + name.replace("`", "``") + "`"


def connect():
    _load_dotenv()
    missing = [k for k in ("MYSQL_HOST", "MYSQL_USER", "MYSQL_PASSWORD") if not os.environ.get(k)]
    if missing:
        sys.exit("Missing " + ", ".join(missing) + " (set them, or run through sops exec-env).")
    return pymysql.connect(host=os.environ["MYSQL_HOST"], user=os.environ["MYSQL_USER"],
                           password=os.environ["MYSQL_PASSWORD"], charset="utf8mb4",
                           cursorclass=pymysql.cursors.DictCursor, autocommit=False,
                           connect_timeout=10, init_command="SET time_zone = '+05:30'")


def employee_name(cur, code):
    cur.execute("""SELECT Person_Accountable FROM alcovedb_2024.employee_master
                    WHERE UPPER(TRIM(Emp_Code)) = %s LIMIT 1""", (code,))
    row = cur.fetchone()
    return (row or {}).get("Person_Accountable")


def table_columns(cur):
    """{(schema, table): {lower col name: (real name, data type)}} for base tables."""
    cur.execute("""
        SELECT c.TABLE_SCHEMA s, c.TABLE_NAME t, c.COLUMN_NAME c, c.DATA_TYPE d
          FROM INFORMATION_SCHEMA.COLUMNS c
          JOIN INFORMATION_SCHEMA.TABLES t
            ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME
         WHERE t.TABLE_TYPE = 'BASE TABLE'""")
    out = {}
    for r in cur.fetchall():
        if r["s"].lower() in SYSTEM_SCHEMAS or r["s"].lower() in ARCHIVE_SCHEMAS:
            continue
        out.setdefault((r["s"], r["t"]), {})[r["c"].lower()] = (r["c"], r["d"].lower())
    return out


def plan(cur, src, dst, apply=False, keep_active=False, move_reportees=False):
    """Every change the handover makes, as lists (main() prints them; the
    Executive Assistant bot's exit transfer calls this directly). With
    apply=False only SELECTs run. Returns {"changed", "review", "items":
    [(label, rows, kind)], "reportees": [{"column", "people", "names"}], "login"}."""
    changed, review, items, reportees = [], [], [], []
    for (schema, table), cols in sorted(table_columns(cur).items()):
        codes = [c for c in CODE_COLS if c in cols and cols[c][1] in TEXT_TYPES]
        rule = OPEN_RULES.get((schema.lower(), table.lower()))
        if rule and rule[0] in cols and rule[0] not in codes:
            codes.append(rule[0])
        derived = HOD_LIVE_COLUMNS.get((schema.lower(), table.lower()))
        if derived:
            codes = [c for c in codes if c != derived[0].lower()]
        if not codes:
            continue
        tname = f"{schema}.{table}"
        skip = (any(w in table.lower() for w in SKIP_TABLE_WORDS)
                or (schema.lower(), table.lower()) in FROZEN_TABLES)
        status = cols.get("status", (None,))[0]

        where_open = []
        if status:
            where_open.append(f"LOWER(TRIM({q(status)})) IN ({','.join(['%s'] * len(OPEN_STATUSES))})")
        if "current_stage" in cols:
            where_open.append(f"COALESCE({q(cols['current_stage'][0])}, '') <> 'Completed'")
        if "is_view" in cols:
            where_open.append(f"{q(cols['is_view'][0])} = 1")
        open_sql = " AND ".join(where_open) or "1=1"
        open_args = list(OPEN_STATUSES) if status else []
        if rule and not status:
            open_sql, open_args = rule[1], []

        for code in codes:
            col = q(cols[code][0])
            base = f"FROM {q(schema)}.{q(table)} WHERE {open_sql} AND "
            exact = f"UPPER(TRIM({col})) = %s"
            pool = (f"{col} LIKE '%%,%%' AND "
                    f"FIND_IN_SET(%s, UPPER(REPLACE({col}, ' ', ''))) > 0")
            other = (f"UPPER({col}) LIKE %s AND UPPER(TRIM({col})) <> %s AND NOT "
                     f"({col} LIKE '%%,%%' AND FIND_IN_SET(%s, UPPER(REPLACE({col}, ' ', ''))) > 0)")

            def count(cond, args):
                cur.execute(f"SELECT COUNT(*) n {base}{cond}", open_args + args)
                return cur.fetchone()["n"]

            n_exact = count(exact, [src])
            n_pool = count(pool, [src])
            n_other = count(other, [f"%{src}%", src, src])
            if not (n_exact or n_pool or n_other):
                continue
            label = f"{tname}.{cols[code][0]}"
            if skip or not (status or rule):
                why = ("frozen table (no longer live work)" if (schema.lower(), table.lower()) in FROZEN_TABLES
                       else "log/history table" if skip else "no status column (master/config)")
                review.append(f"{label}: {n_exact + n_pool + n_other} row(s) - {why}")
                continue
            if n_other:
                review.append(f"{label}: {n_other} open row(s) in an unrecognised format")
            if n_exact:
                if apply:
                    cur.execute(f"UPDATE {q(schema)}.{q(table)} SET {col} = %s "
                                f"WHERE {open_sql} AND {exact}", [dst] + open_args + [src])
                changed.append(f"{label}: {n_exact} open task(s) reassigned")
                items.append((label, n_exact, "reassigned"))
            if n_pool:
                # Strip spaces, swap the token, then drop a duplicate TO if
                # TO was already in the pool.
                swapped = (f"TRIM(BOTH ',' FROM REPLACE(CONCAT(',', UPPER(REPLACE({col}, ' ', '')), ','), "
                           f"CONCAT(',', %s, ','), CONCAT(',', %s, ',')))")
                dropped = (f"TRIM(BOTH ',' FROM REPLACE(CONCAT(',', UPPER(REPLACE({col}, ' ', '')), ','), "
                           f"CONCAT(',', %s, ','), ','))")
                if apply:
                    cur.execute(f"""UPDATE {q(schema)}.{q(table)}
                                       SET {col} = IF(FIND_IN_SET(%s, UPPER(REPLACE({col}, ' ', ''))) > 0,
                                                      {dropped}, {swapped})
                                     WHERE {open_sql} AND {pool}""",
                                [dst, src, src, dst] + open_args + [src])
                changed.append(f"{label}: {n_pool} open task pool(s) updated")
                items.append((label, n_pool, "pool"))

    # The leaver's team: whose HOD / Reporting Doer they are. Listed always;
    # rewritten only with move_reportees.
    for col in REPORTEE_COLS:
        cur.execute(f"""SELECT Emp_Code, Person_Accountable FROM alcovedb_2024.employee_master
                         WHERE UPPER(TRIM({q(col)})) = %s
                           AND UPPER(TRIM(COALESCE(STATUS, ''))) <> 'INACTIVE'
                           AND UPPER(TRIM(Emp_Code)) <> %s""", (src, src))
        rows = cur.fetchall()
        if not rows:
            continue
        who = ", ".join(f"{(r.get('Person_Accountable') or '').strip()} ({(r.get('Emp_Code') or '').strip()})"
                        for r in rows)
        reportees.append({"column": col, "people": [(r.get("Emp_Code") or "").strip() for r in rows],
                          "names": who})
        label = f"alcovedb_2024.employee_master.{col}"
        if move_reportees:
            if apply:
                cur.execute(f"""UPDATE alcovedb_2024.employee_master SET {q(col)} = %s
                                 WHERE UPPER(TRIM({q(col)})) = %s
                                   AND UPPER(TRIM(COALESCE(STATUS, ''))) <> 'INACTIVE'
                                   AND UPPER(TRIM(Emp_Code)) <> %s""", (dst, src, src))
            changed.append(f"{label}: {len(rows)} active employee(s) now report to {dst}: {who}")
            items.append((label, len(rows), "reportees"))
        else:
            review.append(f"{label}: {len(rows)} active employee(s) still have {src} as {col}: {who} "
                          f"(move them with --move-reportees / move_reportees)")

    # Login: same effect as Revoke on /hr/employee_management.
    login = None
    cur.execute("""SELECT STATUS FROM alcovedb_2024.employee_master
                    WHERE UPPER(TRIM(Emp_Code)) = %s""", (src,))
    row = cur.fetchone()
    if not keep_active and row and (row["STATUS"] or "").strip().upper() != "INACTIVE":
        if apply:
            cur.execute("""UPDATE alcovedb_2024.employee_master SET STATUS = 'INACTIVE'
                            WHERE UPPER(TRIM(Emp_Code)) = %s""", (src,))
            cur.execute("""UPDATE alcovedb_2024.emp_active_sessions SET Session_Token = %s
                            WHERE UPPER(TRIM(Emp_Code)) = %s""",
                        ("revoked:" + secrets.token_urlsafe(12), src))
        login = f"alcovedb_2024.employee_master: STATUS {row['STATUS']!r} -> 'INACTIVE', session ended"
        changed.append(login)
    return {"changed": changed, "review": review, "items": items, "reportees": reportees, "login": login}



def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--from", dest="src", required=True)
    ap.add_argument("--to", dest="dst", required=True)
    ap.add_argument("--apply", action="store_true", help="write the changes (default: preview)")
    ap.add_argument("--keep-active", action="store_true",
                    help="FROM is staying: move the tasks but leave their login ACTIVE")
    ap.add_argument("--move-reportees", action="store_true",
                    help="also make TO the HOD / Reporting Doer of everyone FROM leads")
    a = ap.parse_args()
    src, dst = a.src.strip().upper(), a.dst.strip().upper()

    conn = connect()
    cur = conn.cursor()
    src_name, dst_name = employee_name(cur, src), employee_name(cur, dst)
    if not dst_name:
        sys.exit(f"{dst} is not in employee_master.")
    print(f"{'APPLY' if a.apply else 'PREVIEW'}: {src} ({src_name}) -> {dst} ({dst_name})\n")

    res = plan(cur, src, dst, apply=a.apply, keep_active=a.keep_active, move_reportees=a.move_reportees)
    changed, review = res["changed"], res["review"]
    print("Changes" + ("" if a.apply else " (not written)") + ":")
    print("\n".join("  " + c for c in changed) or "  none")
    print("\nNot changed - review by hand:")
    print("\n".join("  " + r for r in review) or "  none")

    if a.apply:
        conn.commit()
        print("\nCommitted.")
    else:
        conn.rollback()
        print("\nPreview only. Re-run with --apply to write.")
    conn.close()


if __name__ == "__main__":
    main()
