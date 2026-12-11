"""
Ready-made process reports with charts (owner, Dec 2026: "rich, ready-made
reports with charts"). Three read-only tools, each returning a short
findings summary and an Alcove-branded PDF (pdf_report.build, charts):

  report_fms_performance   one FMS Engine FMS over N months
  report_delegation_health open delegations: ageing, stale, flow, delegators
  report_sales_trend       Sangam sales month by month (bookings,
                           cancellations, collections vs demand, agreement
                           pending, unsold stock)

DEFINITIONS (portal: New Intrasite V2)

FMS performance (engine FMS only: the step history lives in the FMS
Engine's task_updates; hard-coded FMS such as Sales Collection / Scaffolding
are refused with that reason). Name matching is features.fms_flowchart's.
  Raised        <task_db>.tasks rows by created_at month; a cancelled task
                is kept (fms_engine.py:3640 _cancel_row sets is_view = 0 AND
                status 'Cancelled'), other is_view = 0 rows are not counted.
  Completed     status Completed / Done; completion time = tasks.actual_time
                (fms_engine.py:3617 _finish_task sets it, and planned_end_time,
                to the finishing moment; planned_end_time is the fallback).
  Cycle time    created_at -> completion, calendar days; median and p80 per
                completion month (MySQL 8 window functions).
  Step time     each task_updates row (fms_engine.py:3477 _write_update: one
                row per step LEFT, planned_end_time = that step's deadline,
                actual_time = when it was left) timed from the previous row of
                the same task (LAG), or from the task's created_at for the
                first step; calendar hours. Parallel / join rows, link steps
                and cancel / stop transitions are left out, as the EM Report
                does (APP.py:5263 _em_stage_cancel_clause, :5179
                _em_stage_source_meta; features.insights._done_branch).
  On time       actual_time <= planned_end_time of that row (EM Report,
                APP.py:5169 _em_stage_due, before any PC follow-up).
  Allowed TAT   fms_step.tat_value / tat_unit / deadline_rule in words
                (features.fms_flowchart.tat_text, fms_engine.py:517); a day
                of TAT = 8.5 working hours (fms_engine.py:117 DAY_HOURS), so
                the allowed hours are WORKING hours while the actual times
                are calendar hours - on-time % is the like-for-like measure.
  Returns       a task_updates row whose to_stage comes earlier in the
                flow (fms_step.sort) than its from_stage: sent back.
  Doer          the EM Report's per-row doer (APP.py:5001
                _em_stage_doer_expr: submit_id, submit_emp_id, actual_emp_id,
                emp_id) via features.insights._done_branch.
  Pending now   the Master Pending dashboard rule (features.insights._target
                -> pc_desk.PC_PENDING_WHERE, APP.py:30893), by current step
                and holder (the tasks row's doer column).
  Cancelled     status Cancelled; reasons and the step it was cancelled at
                from alcovedb_2024.fms_task_cancellations (fms_engine.py:110,
                3640): remark, prev_stage, cancelled_at.
  Access        company-wide for the full-access list and for the FMS's
                viewers / super users (fms_definition_access) and the engine
                admins / designers (fms_access) - fms_engine.py:2966
                fms_can_view_all. Anyone else: only tasks raised by or
                assigned to people in their scope, steps done by them.

Delegation health (alcovedb_2024.delegation_tasks)
  Open          status IN ('Pending','Revision'): the portal's pending list /
                export (APP.py:15984) and its duplicate check (APP.py:15077).
                'Shifted' rows are retired rows (a new row with a new task_id
                carries the task on, APP.py:4451-4471) and are not open.
  Planned       GREATEST(first/second/third_complete_date) (APP.py:4492
                _em_deleg_plan_sql); overdue = planned < now; days late =
                now - planned.
  Age           now - created_at (bucketed).
  Last update   latest delegation_task_history entry of the row, else
                updated_at unless it is the 31-Oct-2026 bulk stamp
                (APP.py:4473-4490), else created_at. Stale = no update for
                more than 60 days.
  Delegator     created_by (APP.py:16315 new_delegation); a row whose
                created_by is the doer was self-raised (APP.py:15088).
  Opened        rows by created_at month, rows made by a cross-week shift
                ("Created due to shift outside week", APP.py:15590) left out.
  Closed        status Complete, at the history 'Completed' time (APP.py
                _EM_DELEG_DONE_JOIN / _EM_DELEG_ACTUAL :4481-4490).
  Inactive      doer STATUS = INACTIVE in Employee_Master (the portal hides
                these from most views, APP.py:14772 DELEGATION_ACTIVE_SQL):
                listed as clean-up candidates.
  Access        company-wide for scope.all_access; otherwise doers in the
                asker's scope (tasks.py rules).

Sales trend (New Kolkata - Sangam, alcove_sales, project_id 16) - reuses
features.sales_reports and its access list (the portal's Reports list,
APP.py:48332-48352).
  Bookings      sales_booking_master + booking_cancellation loaded the way the
                portal does (sales_reports._rpt_rec_load, APP.py:57509);
                month = month_of_booking else booking date (APP.py
                _rpt_rec_month). Gross = every booking made that month (ERP
                Issue records dropped, APP.py:57337 _rpt_rec_links);
                standing = still standing today in its original month
                (rpt_live_sales_by_month, APP.py:57542, the Sales
                Consolidated report).
  Cancellations booking_cancellation by cancellation_date month and status:
                Cancellation Before / After Agreement = cancel (APP.py:58748
                rpt_target_achievement_rows), Transfer, Unit Resale, Revived.
  Collections   collection_receipts.cheque_amt by receipt month, Sangam
                (APP.py:58210 rpt_collection_consolidated_rows); a month with
                no upload shows the frozen reference figure.
  Demand        Sales Collection FMS demand tasks (sales_collection_fms.tasks
                demand_amount by created_at month, Sangam; APP.py:45504-45649,
                46016) - the demand intimations raised that month. Snapshot:
                total demand raised and outstanding from the Collection
                Outstanding report (APP.py:56826).
  Agreement     standing bookings with no agreement_date at each month end
                (from booking month x agreement month counts); today's figure
                is the Agreement Pending report (APP.py:57748).
  Unsold stock  today: raw_sheet Unsold + Not Open for Sale (APP.py:56319).
                Earlier month ends are RECONSTRUCTED: today's stock + bookings
                made after that month - cancellations after it (changes to
                Not Open for Sale are not dated, so this is an estimate).
  Never read: customer names / mobiles / e-mails (only hashed name keys the
  portal's own linking uses), cancellation remarks.

Read-only: no ACTIONS. Queries are bounded (aggregated in SQL) because the
data server is shared (60 requests / minute, 2000 / hour).
"""

import re
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

import tasks

NAME = "reports_process"
PROMPT = (
    "- Process reports (PDF with charts): report_fms_performance for 'how is the <FMS> process doing / "
    "slowest steps / TAT vs actual / cycle time'; report_delegation_health for 'delegation clean-up / "
    "ageing / stale delegations / who gives most delegations'; report_sales_trend for 'Sangam sales trend: "
    "bookings, cancellations, collections vs demand, agreement pending, unsold stock month by month'. "
    "Each returns findings to summarise in a few lines; the PDF goes with your reply.")

_COLL = "COLLATE utf8mb4_general_ci"
_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_STEP = re.compile(r"^[A-Za-z0-9_]{1,20}$")
_CODE = re.compile(r"^[A-Z]{2}[0-9]{4,6}$")
_lock = threading.Lock()
_cache = {}
CACHE_S = 300
DAY_HOURS = 8.5                       # fms_engine.py:117
STALE_DAYS = 60
BULK_STAMP = ("2026-10-31 14:21:34", "2026-10-31 14:21:35")      # APP.py:4486
AGE_BUCKETS = [(0, 30, "0-30 d"), (31, 60, "31-60 d"), (61, 90, "61-90 d"), (91, 180, "91-180 d"),
               (181, 365, "181-365 d"), (366, 100000, "> 1 year")]


# ── small helpers ───────────────────────────────────────────────────────────
def _t(expr):
    return tasks._txt(expr)


def _i(v):
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _fo(v):
    """float or None."""
    if v in (None, "", "None"):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pct(a, b):
    return round(100.0 * a / b, 1) if b else None


def _dt(v):
    if v in (None, "", "None"):
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    return tasks._d(v)


def _now():
    return tasks.now().replace(tzinfo=None, microsecond=0)


def _lit_dt(d):
    return f"'{d:%Y-%m-%d %H:%M:%S}'"


def _mine(scope):
    me = scope.me or {}
    return {str(c).strip().upper() for c in [me.get("emp_code"), *(me.get("aliases") or [])] if c}


def _codes_lst(codes):
    return ",".join(f"'{c}'" for c in sorted(codes) if _CODE.match(c))


def _months(n, default, hi):
    try:
        n = int(n or default)
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, hi))


def _month_keys(n, today=None):
    """The last n calendar months ending with the current one: (keys, first day)."""
    today = today or _now().date()
    y, m = today.year, today.month
    keys = []
    for _ in range(n):
        keys.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    keys.reverse()
    first = date(int(keys[0][:4]), int(keys[0][5:]), 1)
    return keys, first


def _mlabel(k):
    try:
        return datetime.strptime(k, "%Y-%m").strftime("%b %y")
    except ValueError:
        return k


def _month_end(k):
    y, m = int(k[:4]), int(k[5:])
    return (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))


def _hours(h):
    """Readable duration from hours."""
    if h is None:
        return ""
    if h < 48:
        return f"{h:.1f} h"
    return f"{h / 24:.1f} d"


def _cached(key, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_S:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.time(), val)
    return val


def _attach(state, pdf, fname):
    files = state.setdefault("files", [])
    if len(files) >= 5:
        return None
    files.append((pdf, fname, "application/pdf"))
    return fname


def _safe_name(s):
    return re.sub(r"[^A-Za-z0-9]+", "_", str(s or "")).strip("_")[:60] or "report"


def _clean_text(s, n=80):
    """Free text for the PDF: long digit runs (phone / account numbers) masked."""
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    s = re.sub(r"\d[\d\s\-]{6,}\d", "#", s)
    return s[:n]


def _ins():
    from features import insights
    return insights


def _flow():
    from features import fms_flowchart
    return fms_flowchart


def _sales():
    from features import sales_reports
    return sales_reports


def _pdf(title, subtitle, sections, scope):
    import pdf_report
    return pdf_report.build(title, subtitle, sections, prepared_for=(scope.me or {}).get("name", ""))


# ═══════════════════════════════════════════════════════════════════════════
#  1. FMS PERFORMANCE
# ═══════════════════════════════════════════════════════════════════════════
_tu_cols_cache = {}


def _tu_cols(db):
    """Columns of <db>.task_updates: insights' hour cache if it has them, else
    one describe_table (cached 6 h)."""
    ins = _ins()
    cols = (ins._tu.get("cols") or {}).get(db)
    if cols:
        return set(cols)
    hit = _tu_cols_cache.get(db)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    try:
        d = tasks.mcp_client.call_tool("describe_table", {"database": db, "table": "task_updates"}) or {}
        cols = {c.get("name") for c in d.get("columns", [])}
    except tasks.mcp_client.NotConnected:
        raise
    except Exception:  # noqa: BLE001
        cols = set()
    _tu_cols_cache[db] = (time.time(), cols)
    return cols


def _resolve_fms(text):
    """(definition dict, None) or (None, need_choice payload)."""
    flow = _flow()
    how, got = flow.resolve(text)
    if how == "choose":
        return None, {"need_choice": [{"fms_key": e["key"], "title": e["title"]} for e in got],
                      "note": "No report made yet. Ask which FMS they meant, then call report_fms_performance "
                              "again with the fms_key."}
    if how != "ok":
        raise tasks.ScopeError(f"No FMS matches '{text}'. Give its name as on the portal, e.g. 'labour creation', "
                               "'WO all project', 'BOQ'.")
    if got["kind"] != "engine":
        raise tasks.ScopeError(f"{got['title']} is hard-coded in the portal, not on the FMS Engine, so it has no "
                               "step history the report can read.")
    key = got["part"][0] if got.get("part") else got["key"]
    rows = tasks._q("SELECT fms_id, fms_key, title, task_db, current_version, status FROM "
                    f"alcovedb_2024.fms_definition WHERE fms_key = {flow._lit(key)} AND is_view = 1", limit=2)
    if not rows or not _IDENT.match(str(rows[0].get("task_db") or "")):
        raise tasks.ScopeError(f"Could not read the definition of {got['title']} right now.")
    d = dict(rows[0])
    d["menu_title"] = got["title"]
    d["part"] = got.get("part")
    return d, None


def _fms_access(scope, fms_id):
    """'company' or 'team' (fms_engine.py:2966 fms_can_view_all)."""
    if scope.all_access:
        return "company"
    lst = _codes_lst(_mine(scope))
    if not lst:
        return "team"
    rows = tasks._q(
        "SELECT role FROM alcovedb_2024.fms_definition_access WHERE is_view = 1 "
        f"AND fms_id = {int(fms_id)} AND UPPER(TRIM(emp_code)) IN ({lst}) AND role IN ('viewer','superuser') "
        "UNION ALL SELECT role FROM alcovedb_2024.fms_access WHERE is_view = 1 "
        f"AND UPPER(TRIM(emp_code)) IN ({lst}) AND role IN ('admin','designer')", limit=10)
    return "company" if rows else "team"


def _step_defs(fms_id, version):
    rows = tasks._q(
        "SELECT UPPER(TRIM(step_code)) AS code, title, type, sort, tat_value, tat_unit, deadline_rule, "
        "fixed_time, deadline_anchor_step FROM alcovedb_2024.fms_step "
        f"WHERE fms_id = {int(fms_id)} AND version = {int(version or 1)} AND COALESCE(is_view, 1) = 1 "
        "ORDER BY sort, step_code", limit=300)
    out = {}
    for i, r in enumerate(rows):
        code = str(r.get("code") or "")
        if not _STEP.match(code):
            continue
        tv, unit = _fo(r.get("tat_value")), str(r.get("tat_unit") or "hours").lower()
        rule = str(r.get("deadline_rule") or "after_previous").lower()
        allowed = None
        if tv and rule in ("after_previous", ""):
            allowed = tv * DAY_HOURS if unit.startswith("d") else (tv / 60 if unit.startswith("m") else tv)
        out[code] = {"code": code, "title": str(r.get("title") or "").strip()[:80], "type": r.get("type") or "",
                     "sort": _i(r.get("sort")) if r.get("sort") not in (None, "") else i,
                     "tat": _flow().tat_text(r), "allowed_h": allowed}
    return out


def _doer_case(cols, alias="u"):
    doers = [c for c in _ins().DOER_CANDIDATES if c in cols]
    if not doers:
        return None
    return "CASE " + " ".join(
        f"WHEN UPPER(TRIM({_t(f'{alias}.`{c}`')})) REGEXP '^[A-Z]{{2}}[0-9]{{4,6}}$' "
        f"THEN UPPER(TRIM({_t(f'{alias}.`{c}`')}))" for c in doers) + " END"


def _pctl_sql(key, val):
    """SELECT head: per `key`, n, avg, median and p80 of `val` (the FROM must
    give rn / c = ROW_NUMBER / COUNT over PARTITION BY key ORDER BY val)."""
    return (f"SELECT {key}, COUNT(*) AS n, AVG({val}) AS avg_v, "
            f"MAX(CASE WHEN rn = CEIL(0.5 * c) THEN {val} END) AS med_v, "
            f"MAX(CASE WHEN rn = CEIL(0.8 * c) THEN {val} END) AS p80_v")


def _fms_queries(d, steps, tcols, ucols, team_codes, a, now):
    db = d["task_db"]
    start, now_l = _lit_dt(datetime(a.year, a.month, a.day)), _lit_dt(now)
    ins = _ins()
    raiser = next((c for c in ins._RAISER_COLS if c in tcols), None)
    doer = next((c for c in ins._DOER_COLS if c in tcols), None)
    who_t = ""
    if team_codes is not None:
        lst = _codes_lst(team_codes)
        parts = [f"UPPER(TRIM({_t(f't.`{c}`')})) IN ({lst})" for c in (raiser, doer) if c]
        who_t = " AND (" + (" OR ".join(parts) if parts and lst else "1=0") + ")"
    vis = ("(t.`is_view` = 1 OR LOWER(t.`status`) IN ('cancelled','canceled','cancel'))"
           if "is_view" in tcols else "1=1")
    done_col = "actual_time" if "actual_time" in tcols else "planned_end_time"
    completed = "LOWER(t.`status`) IN ('completed','done')"
    cancelled = "LOWER(t.`status`) IN ('cancelled','canceled','cancel','rejected')"
    q = {}
    q["raised"] = (f"SELECT DATE_FORMAT(t.`created_at`, '%Y-%m') AS m, COUNT(*) AS rp_raised, "
                   f"SUM({completed}) AS completed, SUM({cancelled}) AS cancelled "
                   f"FROM `{db}`.`tasks` t WHERE t.`created_at` >= {start} AND {vis}{who_t} GROUP BY m")
    base = (f"SELECT DATE_FORMAT(t.`{done_col}`, '%Y-%m') AS k, "
            f"TIMESTAMPDIFF(MINUTE, t.`created_at`, t.`{done_col}`) / 1440 AS v FROM `{db}`.`tasks` t "
            f"WHERE {completed} AND t.`{done_col}` >= {start} AND t.`created_at` IS NOT NULL "
            f"AND t.`{done_col}` >= t.`created_at`{who_t}")
    base_all = base.replace(f"DATE_FORMAT(t.`{done_col}`, '%Y-%m') AS k", "'ALL' AS k", 1)
    q["cycle"] = (_pctl_sql("k", "v") + " FROM (SELECT k, v, ROW_NUMBER() OVER (PARTITION BY k ORDER BY v) "
                  f"AS rn, COUNT(*) OVER (PARTITION BY k) AS c FROM ({base} UNION ALL {base_all}) x) y "
                  "GROUP BY k")
    # per step timing (task_updates)
    q["steps"] = None
    if {"task_id", "from_stage", "actual_time", "planned_end_time"} <= ucols:
        order = next((c for c in ("update_id", "id") if c in ucols), None)
        sort = {c: s["sort"] for c, s in steps.items()}
        links = sorted(c for c, s in steps.items() if s["type"] == "link")

        def sort_case(col):
            if not sort:
                return "NULL"
            return (f"CASE UPPER(TRIM({col})) " + " ".join(f"WHEN '{c}' THEN {n}" for c, n in sort.items())
                    + " END")
        back = (f"({sort_case('u.to_stage')} < {sort_case('u.from_stage')})" if "to_stage" in ucols else "0")
        conds = [f"u.actual_time >= {start}",
                 "NOT (UPPER(TRIM(COALESCE(u.from_stage, ''))) = 'PARALLEL' "
                 "OR UPPER(TRIM(COALESCE(u.from_stage, ''))) LIKE '%\\_JOIN')"]
        if "to_stage" in ucols:
            conds.append("(u.to_stage IS NULL OR LOWER(TRIM(u.to_stage)) NOT IN "
                         "('canceled','cancelled','cancel','stop','rejected'))")
        if links:
            conds.append("UPPER(TRIM(COALESCE(u.from_stage, ''))) NOT IN (" + ",".join(f"'{c}'" for c in links) + ")")
        if team_codes is not None:
            case = _doer_case(ucols)
            lst = _codes_lst(team_codes)
            conds.append(f"({case}) IN ({lst})" if case and lst else "1=0")
        lag = (f"LAG(u.actual_time) OVER (PARTITION BY u.task_id ORDER BY u.actual_time"
               f"{', u.`' + order + '`' if order else ''}) AS prev_at")
        inner = (f"SELECT UPPER(TRIM(u.from_stage)) AS k, "
                 f"TIMESTAMPDIFF(MINUTE, COALESCE(u.prev_at, t.`created_at`), u.actual_time) / 60 AS v, "
                 f"(u.planned_end_time IS NOT NULL) AS has_due, "
                 f"(u.planned_end_time IS NOT NULL AND u.actual_time <= u.planned_end_time) AS on_time, "
                 f"CASE WHEN u.actual_time > u.planned_end_time THEN "
                 f"TIMESTAMPDIFF(MINUTE, u.planned_end_time, u.actual_time) / 60 ELSE 0 END AS late_h, "
                 f"COALESCE({back}, 0) AS back "
                 f"FROM (SELECT u.*, {lag} FROM `{db}`.`task_updates` u WHERE u.task_id IN "
                 f"(SELECT task_id FROM `{db}`.`task_updates` WHERE actual_time >= {start})) u "
                 f"LEFT JOIN `{db}`.`tasks` t ON t.`task_id` = u.task_id WHERE {' AND '.join(conds)}")
        q["steps"] = (_pctl_sql("k", "v") + ", SUM(has_due) AS has_due, SUM(on_time) AS on_time, "
                      "SUM(late_h) AS late_h, SUM(back) AS rp_back FROM (SELECT x.*, ROW_NUMBER() OVER "
                      "(PARTITION BY k ORDER BY v) AS rn, COUNT(*) OVER (PARTITION BY k) AS c FROM "
                      f"({inner}) x WHERE x.v IS NOT NULL AND x.v >= 0) y GROUP BY k")
    # completions by step and doer (insights._done_branch, the EM rule)
    q["doers"] = ins._done_branch(db, ucols, a, now.date(),
                                  {db: {c for c, s in steps.items() if s["type"] == "link"}})
    # pending now by step and holder
    tg = ins._target(db)
    who_p = who_t
    hold = f"UPPER(TRIM({_t(tg['doer'])}))" if tg["doer"] else "''"
    dl = tg["deadline"]
    over = f"SUM({dl} < {now_l})" if dl else "0"
    over_d = (f"SUM(CASE WHEN {dl} < {now_l} THEN TIMESTAMPDIFF(HOUR, {dl}, {now_l}) ELSE 0 END) / 24"
              if dl else "0")
    q["pending"] = (f"SELECT UPPER(TRIM({_t(tg['stage'])})) AS step, {hold} AS holder, COUNT(*) AS rp_open, "
                    f"{over} AS overdue, {over_d} AS days_over FROM {tg['from']} "
                    f"WHERE {tg['base']} AND ({tg['pending']}){who_p} GROUP BY step, holder")
    # cancellations
    join = ""
    if team_codes is not None:
        join = f" JOIN `{db}`.`tasks` t ON t.`task_id` = c.task_id"
    q["cancel"] = (f"SELECT DATE_FORMAT(c.cancelled_at, '%Y-%m') AS m, UPPER(TRIM(c.prev_stage)) AS step, "
                   f"LEFT(TRIM({_t('c.remark')}), 120) AS reason, COUNT(*) AS rp_cx "
                   f"FROM alcovedb_2024.fms_task_cancellations c{join} WHERE c.source_db = '{db}' "
                   f"AND c.cancelled_at >= {start}{who_t if team_codes is not None else ''} GROUP BY m, step, reason")
    return q


def _run_q(sql, database, failed, label, limit=2000):
    if not sql:
        return []
    try:
        return tasks._q(sql, database=database, limit=limit)
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001 - one part failing must not lose the report
        failed.append(f"{label}: {str(exc)[:140]}")
        return []


def _reason_key(r):
    s = re.sub(r"[^a-z ]+", " ", str(r or "").lower())
    s = re.sub(r"\s+", " ", s).strip()
    return s[:50] or "(no reason given)"


def fms_performance(scope, fms, months=6, state=None):
    if not str(fms or "").strip():
        raise tasks.ScopeError("Which FMS? Give its name, e.g. 'labour creation'.")
    n_months = _months(months, 6, 24)
    d, choice = _resolve_fms(fms)
    if choice:
        return choice
    access = _fms_access(scope, d["fms_id"])
    team = None if access == "company" else set(scope.codes)
    db = d["task_db"]
    ins = _ins()
    tcols = ins._tasks_cols(db)
    if not tcols or not {"task_id", "status", "created_at"} <= tcols:
        raise tasks.ScopeError(f"{d['title']}: its task table could not be read right now.")
    ucols = _tu_cols(db)
    steps = _step_defs(d["fms_id"], d.get("current_version"))
    keys, a = _month_keys(n_months)
    now = _now()
    q = _fms_queries(d, steps, tcols, ucols, team, a, now)
    failed = []
    raised = _run_q(q["raised"], db, failed, "raised per month", 100)
    cycle = _run_q(q["cycle"], db, failed, "cycle time", 100)
    step_rows = _run_q(q["steps"], db, failed, "step times", 500)
    doer_rows = _run_q(q["doers"], db, failed, "step doers", 2000)
    pend_rows = _run_q(q["pending"], db, failed, "pending now", 2000)
    cx_rows = _run_q(q["cancel"], "alcovedb_2024", failed, "cancellations", 1000)
    if q["steps"] is None:
        failed.append("step times: this FMS's task_updates table has no usable history columns.")
    if team is not None:
        doer_rows = [r for r in doer_rows if str(r.get("doer") or "").upper() in team]

    # month series
    by_m = {r.get("m"): r for r in raised}
    cyc = {r.get("k"): r for r in cycle}
    raised_s = [_i((by_m.get(k) or {}).get("rp_raised")) for k in keys]
    cx_s = [_i((by_m.get(k) or {}).get("cancelled")) for k in keys]
    done_s = [_i((cyc.get(k) or {}).get("n")) for k in keys]
    med_s = [round(_f((cyc.get(k) or {}).get("med_v")), 1) for k in keys]
    p80_s = [round(_f((cyc.get(k) or {}).get("p80_v")), 1) for k in keys]
    overall = cyc.get("ALL") or {}

    # people
    codes = {str(r.get("doer") or "").upper() for r in doer_rows}
    for r in pend_rows:
        codes |= {c.strip().upper() for c in str(r.get("holder") or "").split(",") if c.strip()}
    info = ins.people({c for c in codes if _CODE.match(c)})
    nm = lambda c: ins._name(info, c)  # noqa: E731

    # per step
    top_doer = defaultdict(Counter)
    for r in doer_rows:
        top_doer[str(r.get("step") or "").upper()][str(r.get("doer") or "").upper()] += _i(r.get("n"))
    pend = defaultdict(lambda: {"open": 0, "overdue": 0, "days_over": 0.0, "holders": Counter()})
    holders_all = Counter()
    for r in pend_rows:
        s = str(r.get("step") or "").upper() or "-"
        p = pend[s]
        n = _i(r.get("rp_open"))
        p["open"] += n
        p["overdue"] += _i(r.get("overdue"))
        p["days_over"] += _f(r.get("days_over"))
        hs = [c.strip().upper() for c in str(r.get("holder") or "").split(",") if c.strip()] or ["(no doer)"]
        for h in hs:
            p["holders"][h] += n
            holders_all[h] += n
    srows = {str(r.get("k") or "").upper(): r for r in step_rows}
    order = sorted(set(srows) | set(pend) | {c for c, s in steps.items() if s["type"] not in ("start", "stop", "link")},
                   key=lambda c: (steps.get(c, {}).get("sort", 9999), c))
    step_out = []
    for c in order:
        s, r, p = steps.get(c, {}), srows.get(c, {}), pend.get(c)
        n = _i(r.get("n"))
        has_due = _i(r.get("has_due"))
        on = _i(r.get("on_time"))
        late = has_due - on
        top = top_doer.get(c, Counter()).most_common(1)
        holder = (p["holders"].most_common(1) if p else [])
        step_out.append({
            "step": c, "title": s.get("title") or "", "allowed": s.get("tat") or "", "allowed_h": s.get("allowed_h"),
            "done": n, "on_time_pct": _pct(on, has_due), "avg_h": _fo(r.get("avg_v")),
            "median_h": _fo(r.get("med_v")), "p80_h": _fo(r.get("p80_v")),
            "avg_late_h": round(_f(r.get("late_h")) / late, 1) if late > 0 else None,
            "returns": _i(r.get("rp_back")),
            "top_doer": f"{nm(top[0][0])} ({top[0][1]})" if top else "",
            "pending": p["open"] if p else 0, "overdue": p["overdue"] if p else 0,
            "avg_days_over": round(p["days_over"] / p["overdue"], 1) if p and p["overdue"] else None,
            "top_holder": (f"{nm(holder[0][0])} ({holder[0][1]} of {p['open']})" if holder else ""),
            "_holder_share": (holder[0][1] / p["open"]) if holder and p["open"] else 0,
            "_holder": nm(holder[0][0]) if holder else ""})

    # cancellations
    cx_total = sum(cx_s)
    reasons, cx_steps = Counter(), Counter()
    sample = {}
    for r in cx_rows:
        n = _i(r.get("rp_cx"))
        k = _reason_key(r.get("reason"))
        reasons[k] += n
        sample.setdefault(k, _clean_text(r.get("reason"), 90) or "(no reason given)")
        cx_steps[str(r.get("step") or "-").upper()] += n
    raised_total = sum(raised_s)

    # findings
    ranked = sorted([s for s in step_out if s["done"] >= 5 and s["median_h"] is not None],
                    key=lambda s: -(s["median_h"] or 0))[:3]
    slow = []
    for s in ranked:
        why = []
        if s["on_time_pct"] is not None and s["on_time_pct"] < 70:
            why.append(f"only {s['on_time_pct']:g}% done within the allowed time"
                       + (f" (late ones by {_hours(s['avg_late_h'])} on average)" if s["avg_late_h"] else ""))
        if s["returns"] and s["returns"] >= max(2, 0.1 * s["done"]):
            why.append(f"{s['returns']} sent back for rework")
        if s["pending"] and s["_holder_share"] >= 0.5 and s["pending"] >= 3:
            why.append(f"{s['_holder']} holds {round(100 * s['_holder_share'])}% of its {s['pending']} pending")
        if s["overdue"]:
            why.append(f"{s['overdue']} overdue now" + (f", {s['avg_days_over']:g} days late on average"
                                                        if s["avg_days_over"] else ""))
        if s["allowed_h"] and s["median_h"] and s["median_h"] > 2 * s["allowed_h"]:
            why.append(f"median {_hours(s['median_h'])} against "
                       f"{s['allowed'].replace(' from reaching this step', '')} allowed")
        if not why:
            why.append("mostly within its allowed time, so no single cause stands out")
        slow.append({"step": s["step"], "title": s["title"], "median": _hours(s["median_h"]),
                     "p80": _hours(s["p80_h"]), "drivers": why})
    findings = []
    if raised_total or sum(done_s):
        findings.append(f"{raised_total} raised and {sum(done_s)} completed in the last {n_months} months"
                        + (f"; {cx_total} of those raised were cancelled ({_pct(cx_total, raised_total):g}%)."
                           if cx_total and raised_total else "."))
    if overall.get("n"):
        findings.append(f"Raise to completion: median {_f(overall.get('med_v')):.1f} days, 80% within "
                        f"{_f(overall.get('p80_v')):.1f} days ({_i(overall.get('n'))} completed).")
    tot_pend = sum(s["pending"] for s in step_out)
    tot_over = sum(s["overdue"] for s in step_out)
    if tot_pend:
        findings.append(f"Pending now: {tot_pend}, of which {tot_over} overdue.")
    for i, s in enumerate(slow, 1):
        findings.append(f"Slow step {i}: {s['step']} {s['title']} - median {s['median']}, p80 {s['p80']}; "
                        + "; ".join(s["drivers"]) + ".")
    if reasons:
        k, n = reasons.most_common(1)[0]
        findings.append(f"Most common cancellation reason: \"{sample[k]}\" ({n}).")
    if not findings:
        findings.append(f"No {d['title']} activity in the last {n_months} months"
                        + ("" if team is None else " for the people you may see") + ".")

    title = d.get("menu_title") or d["title"]
    out = {"fms": title, "fms_key": d["fms_key"], "months": n_months,
           "period": f"{_mlabel(keys[0])} - {_mlabel(keys[-1])}", "as_of": now.strftime("%d %b %Y %H:%M"),
           "coverage": ("whole FMS" if team is None else "only tasks raised by / with people you may see"),
           "findings": findings, "slowest_steps": slow,
           "totals": {"raised": raised_total, "completed": sum(done_s), "cancelled": cx_total,
                      "pending_now": tot_pend, "overdue_now": tot_over,
                      "median_cycle_days": round(_f(overall.get("med_v")), 1) if overall.get("n") else None,
                      "p80_cycle_days": round(_f(overall.get("p80_v")), 1) if overall.get("n") else None},
           **({"sources_failed": failed} if failed else {})}
    if state is not None:
        secs = _fms_sections(out, keys, raised_s, done_s, cx_s, med_s, p80_s, step_out, holders_all, nm,
                             reasons, sample, cx_steps, d)
        sub = (f"{out['period']} · {out['coverage']}"
               + (" · DRAFT definition" if str(d.get("status") or "").lower() not in ("", "published") else ""))
        fname = _attach(state, _pdf(f"FMS performance - {title}", sub, secs, scope),
                        f"FMS_performance_{_safe_name(title)}_{now:%Y%m%d}.pdf")
        out["pdf"] = fname or "not attached (5 files already in this reply)"
    return out


def _fms_sections(out, keys, raised_s, done_s, cx_s, med_s, p80_s, step_out, holders_all, nm, reasons, sample,
                  cx_steps, d):
    labels = [_mlabel(k) for k in keys]
    secs = [{"heading": "Findings", "text": "\n".join("• " + f for f in out["findings"])}]
    secs.append({"heading": "Raised and completed per month",
                 "charts": [{"type": "line", "title": "Tasks per month", "labels": labels,
                             "series": [{"name": "Raised", "values": raised_s},
                                        {"name": "Completed", "values": done_s},
                                        {"name": "Cancelled", "values": cx_s}]}],
                 "table": {"columns": ["Month", "Raised", "Completed", "Cancelled (of raised)", "Cancel %"],
                           "rows": [[labels[i], raised_s[i], done_s[i], cx_s[i],
                                     f"{_pct(cx_s[i], raised_s[i]) or 0:g}%"] for i in range(len(keys))]}})
    secs.append({"heading": "Cycle time (raise to completion)",
                 "text": "By completion month, calendar days. p80 = 80% of tasks finished within this.",
                 "charts": [{"type": "line", "title": "Cycle time, days", "labels": labels,
                             "series": [{"name": "Median", "values": med_s}, {"name": "p80", "values": p80_s}]}],
                 "table": {"columns": ["Month", "Completed", "Median days", "p80 days"],
                           "rows": [[labels[i], done_s[i], med_s[i], p80_s[i]] for i in range(len(keys))]}})
    timed = [s for s in step_out if s["done"]]
    if timed:
        secs.append({"heading": "Steps: allowed vs actual",
                     "text": "Actual = time from reaching the step to leaving it (calendar). Allowed is in working "
                             "time (1 day = 8.5 h), so compare with on-time %, which uses each step's own deadline.",
                     "charts": [{"type": "hbar", "title": "Median time at step (hours)",
                                 "labels": [f"{s['step']} {s['title'][:18]}" for s in timed],
                                 "series": [{"name": "Median h", "values": [round(s["median_h"] or 0, 1)
                                                                           for s in timed]}]},
                                {"type": "bar", "title": "On-time % by step",
                                 "labels": [s["step"] for s in timed],
                                 "series": [{"name": "On time %", "values": [s["on_time_pct"] or 0 for s in timed]}]}],
                     "table": {"columns": ["Step", "Title", "Allowed", "Done", "On time %", "Avg", "Median", "p80",
                                           "Avg late by", "Returns", "Done most by"],
                               "rows": [[s["step"], s["title"], s["allowed"], s["done"],
                                         "" if s["on_time_pct"] is None else f"{s['on_time_pct']:g}%",
                                         _hours(s["avg_h"]), _hours(s["median_h"]), _hours(s["p80_h"]),
                                         _hours(s["avg_late_h"]), s["returns"], s["top_doer"]] for s in timed]}})
    pend = [s for s in step_out if s["pending"]]
    if pend:
        secs.append({"heading": "Pending now by step",
                     "charts": [{"type": "stacked", "title": "Pending by step", "labels": [s["step"] for s in pend],
                                 "series": [{"name": "Within time", "values": [s["pending"] - s["overdue"] for s in pend]},
                                            {"name": "Overdue", "values": [s["overdue"] for s in pend]}]},
                                {"type": "hbar", "title": "Who holds the most pending",
                                 "labels": [nm(c) for c, _ in holders_all.most_common(12)],
                                 "series": [{"name": "Pending", "values": [n for _, n in holders_all.most_common(12)]}]}],
                     "table": {"columns": ["Step", "Title", "Pending", "Overdue", "Avg days overdue", "Held most by"],
                               "rows": [[s["step"], s["title"], s["pending"], s["overdue"], s["avg_days_over"] or "",
                                         s["top_holder"]] for s in pend]}})
    if reasons:
        secs.append({"heading": "Cancellations",
                     "text": f"{out['totals']['cancelled']} of {out['totals']['raised']} tasks raised in the period "
                             "were cancelled. Reasons as typed on the portal (grouped by wording).",
                     "charts": [{"type": "pie", "title": "Cancelled at step",
                                 "labels": [s for s, _ in cx_steps.most_common(7)],
                                 "series": [{"name": "Cancelled", "values": [n for _, n in cx_steps.most_common(7)]}]}],
                     "table": {"columns": ["Reason", "Count"],
                               "rows": [[sample[k], n] for k, n in reasons.most_common(15)]}})
    secs.append({"heading": "How this is measured", "text": (
        f"Source: {d['task_db']} (tasks, task_updates) and alcovedb_2024.fms_task_cancellations; step rules from "
        "the FMS Engine definition. On time = step left by its deadline (EM Report rule). Returns = moved back to "
        "an earlier step. Pending = Master Pending dashboard rule. Parallel / join / link steps and cancel "
        "transitions are not timed." + (" " + "; ".join(out.get("sources_failed", [])) if out.get("sources_failed")
                                        else ""))})
    return secs


# ═══════════════════════════════════════════════════════════════════════════
#  2. DELEGATION HEALTH
# ═══════════════════════════════════════════════════════════════════════════
_PLAN = ("CAST(GREATEST(COALESCE(d.first_complete_date,'1000-01-01 00:00:00'),"
         "COALESCE(d.second_complete_date,'1000-01-01 00:00:00'),"
         "COALESCE(d.third_complete_date,'1000-01-01 00:00:00')) AS DATETIME)")
_UPD = (f"CASE WHEN d.updated_at BETWEEN '{BULK_STAMP[0]}' AND '{BULK_STAMP[1]}' THEN NULL ELSE d.updated_at END")
_SHIFT_ROW = "COALESCE(d.remarks, '') NOT LIKE 'Created due to shift outside week%'"


def _deleg_codes(scope, scope_filter):
    """(codes or None for the whole company, label)."""
    f = str(scope_filter or "").strip()
    low = f.lower()
    ins = _ins()
    m = re.match(r"^(?:dept|department)\s*[:\-]?\s*(.+)$", low)
    if m:
        return set(ins._department_codes(scope, m.group(1))), f"department {m.group(1).title()}"
    if low in ("", "company", "all", "everyone", "whole company", "organisation", "organization"):
        if scope.all_access:
            return None, "whole company"
        return set(scope.codes), "you and your team"
    if low in ("team", "my team"):
        if scope.all_access:
            return None, "whole company"
        return set(scope.codes), "you and your team"
    codes, close = ins.resolve_fuzzy(scope, f)
    info = ins.people(codes)
    return set(codes), ", ".join(sorted({ins._name(info, c) for c in codes}))


def _deleg_base(where_codes, now_l):
    return (f"SELECT d.id, d.task_id, d.task_name, UPPER(TRIM({_t('d.emp_code')})) AS emp, "
            f"UPPER(TRIM({_t('d.created_by')})) AS giver, d.created_at, {_PLAN} AS planned, "
            f"GREATEST(d.created_at, COALESCE(h.last_at, d.created_at), COALESCE({_UPD}, d.created_at)) AS last_upd "
            f"FROM alcovedb_2024.delegation_tasks d LEFT JOIN (SELECT delegation_id, MAX(created_at) AS last_at "
            f"FROM alcovedb_2024.delegation_task_history GROUP BY delegation_id) h ON h.delegation_id = d.id "
            f"WHERE d.status IN ('Pending','Revision'){where_codes}")


def delegation_health(scope, scope_filter="", months=12, state=None):
    codes, label = _deleg_codes(scope, scope_filter)
    if codes is not None and not codes:
        raise tasks.ScopeError("No one to report on.")
    n_months = _months(months, 12, 24)
    keys, a = _month_keys(n_months)
    now = _now()
    now_l = _lit_dt(now)
    stale_l = _lit_dt(now - timedelta(days=STALE_DAYS))
    wc = f" AND UPPER(TRIM({_t('d.emp_code')})) IN ({_codes_lst(codes)})" if codes is not None else ""
    base = _deleg_base(wc, now_l)
    age = f"DATEDIFF({now_l}, D.created_at)"
    buckets = ", ".join(f"SUM({age} BETWEEN {lo} AND {hi}) AS a{i}" for i, (lo, hi, _) in enumerate(AGE_BUCKETS))
    emp = ("SELECT UPPER(TRIM(Emp_Code)) AS c, MAX(Person_Accountable) AS name, MAX(Department) AS dept, "
           "MIN(UPPER(TRIM(COALESCE(STATUS,''))) = 'INACTIVE') AS inactive FROM alcovedb_2024.Employee_Master "
           "GROUP BY c")
    failed = []
    per_doer, last = [], ""
    for _ in range(20):                    # keyset pages: the data server cuts long answers silently
        page = _run_q(f"SELECT D.emp, MAX(e.name) AS name, MAX(e.dept) AS dept, MAX(e.inactive) AS inactive, "
                      f"COUNT(*) AS rp_open, SUM(D.planned < {now_l}) AS overdue, "
                      f"SUM(CASE WHEN D.planned < {now_l} THEN TIMESTAMPDIFF(HOUR, D.planned, {now_l}) ELSE 0 END) "
                      f"/ 24 AS late_days, SUM(D.last_upd < {stale_l}) AS stale, SUM(D.giver = D.emp) AS self_raised, "
                      f"MIN(D.created_at) AS oldest, {buckets} FROM ({base}) D LEFT JOIN ({emp}) e "
                      f"ON {_t('e.c')} = {_t('D.emp')} WHERE D.emp > '{last}' GROUP BY D.emp ORDER BY D.emp "
                      f"LIMIT 300", "alcovedb_2024", failed, "open delegations by doer", 300)
        if not page:
            break
        per_doer += page
        last = re.sub(r"[^A-Z0-9]", "", str(page[-1].get("emp") or "").upper())
        if len(page) < 300 or not last:
            break
    givers = _run_q(f"SELECT D.giver, COUNT(*) AS rp_given, SUM(D.giver <> D.emp) AS to_others, "
                    f"SUM(D.planned < {now_l}) AS overdue, SUM(D.last_upd < {stale_l}) AS stale, "
                    f"COUNT(DISTINCT D.emp) AS people FROM ({base}) D GROUP BY D.giver "
                    f"ORDER BY to_others DESC LIMIT 25", "alcovedb_2024", failed, "delegators", 25)
    opened = _run_q(f"SELECT DATE_FORMAT(d.created_at, '%Y-%m') AS m, COUNT(*) AS rp_opened "
                    f"FROM alcovedb_2024.delegation_tasks d WHERE d.created_at >= '{a:%Y-%m-%d}' AND {_SHIFT_ROW}"
                    f"{wc} GROUP BY m", "alcovedb_2024", failed, "opened per month", 100)
    closed = _run_q(f"SELECT DATE_FORMAT(x.done_at, '%Y-%m') AS m, COUNT(*) AS rp_closed FROM (SELECT "
                    f"COALESCE(hd.done_at, {_UPD}) AS done_at FROM alcovedb_2024.delegation_tasks d LEFT JOIN "
                    f"(SELECT delegation_id, MAX(created_at) AS done_at FROM alcovedb_2024.delegation_task_history "
                    f"WHERE action = 'Completed' GROUP BY delegation_id) hd ON hd.delegation_id = d.id "
                    f"WHERE d.status = 'Complete'{wc}) x WHERE x.done_at >= '{a:%Y-%m-%d}' GROUP BY m",
                    "alcovedb_2024", failed, "closed per month", 100)
    # oldest open item of the 25 people holding most
    top = sorted(per_doer, key=lambda r: -_i(r.get("rp_open")))[:25]
    oldest = []
    if top:
        lst = _codes_lst({str(r.get("emp") or "").upper() for r in top})
        if lst:
            oldest = _run_q(f"SELECT D.emp, D.task_id, D.task_name, D.created_at, D.planned FROM ({base}) D "
                            f"JOIN (SELECT UPPER(TRIM({_t('d.emp_code')})) AS emp, MIN(d.created_at) AS mn "
                            f"FROM alcovedb_2024.delegation_tasks d WHERE d.status IN ('Pending','Revision') "
                            f"AND UPPER(TRIM({_t('d.emp_code')})) IN ({lst}) GROUP BY emp) M "
                            f"ON {_t('M.emp')} = {_t('D.emp')} AND M.mn = D.created_at WHERE D.emp IN ({lst}) "
                            f"ORDER BY D.created_at", "alcovedb_2024", failed, "oldest per person", 100)

    tot = Counter()
    by_dept = defaultdict(lambda: [0] * len(AGE_BUCKETS))
    inactive = []
    for r in per_doer:
        n = _i(r.get("rp_open"))
        tot["open"] += n
        tot["overdue"] += _i(r.get("overdue"))
        tot["late_days"] += _f(r.get("late_days"))
        tot["stale"] += _i(r.get("stale"))
        tot["self"] += _i(r.get("self_raised"))
        dept = str(r.get("dept") or "").strip() or "(not on roster)"
        for i in range(len(AGE_BUCKETS)):
            v = _i(r.get(f"a{i}"))
            by_dept[dept][i] += v
            tot[f"a{i}"] += v
        if _i(r.get("inactive")):
            inactive.append(r)
            tot["inactive_open"] += n
    avg_late = round(tot["late_days"] / tot["overdue"], 1) if tot["overdue"] else None
    dept_rank = sorted(by_dept, key=lambda k: -sum(by_dept[k]))
    show = dept_rank[:7]
    rest = [sum(by_dept[k][i] for k in dept_rank[7:]) for i in range(len(AGE_BUCKETS))]

    om = {r.get("m"): _i(r.get("rp_opened")) for r in opened}
    cm = {r.get("m"): _i(r.get("rp_closed")) for r in closed}
    opened_s, closed_s = [om.get(k, 0) for k in keys], [cm.get(k, 0) for k in keys]

    info = _ins().people({str(r.get("giver") or "").upper() for r in givers})
    giver_rows = [{"delegator": _ins()._name(info, str(r.get("giver") or "").upper()),
                   "open_given_to_others": _i(r.get("to_others")), "self_raised": _i(r.get("rp_given")) - _i(r.get("to_others")),
                   "overdue": _i(r.get("overdue")), "stale": _i(r.get("stale")), "people": _i(r.get("people"))}
                  for r in givers if _i(r.get("to_others"))]
    names = {str(r.get("emp") or "").upper(): (str(r.get("name") or "").strip() or str(r.get("emp") or ""))
             for r in per_doer}
    oldest_rows = []
    seen = set()
    for r in oldest:
        e = str(r.get("emp") or "").upper()
        if e in seen:
            continue
        seen.add(e)
        cr, pl = _dt(r.get("created_at")), _dt(r.get("planned"))
        oldest_rows.append({"person": names.get(e, e), "task_id": r.get("task_id"),
                            "task": _clean_text(r.get("task_name"), 70),
                            "raised": cr.strftime("%d %b %Y") if cr else "",
                            "age_days": (now - cr).days if cr else None,
                            "days_late": (now - pl).days if pl and pl < now else 0})
    oldest_rows.sort(key=lambda x: -(x["age_days"] or 0))
    heavy = sorted(per_doer, key=lambda r: -_i(r.get("rp_open")))[:15]

    # suggestions
    sugg = []
    if tot["inactive_open"]:
        sugg.append(f"{tot['inactive_open']} open delegations sit with {len(inactive)} "
                    f"{'person' if len(inactive) == 1 else 'people'} who have left "
                    "(INACTIVE): reassign or close them in one go.")
    if tot["stale"]:
        sugg.append(f"{tot['stale']} open delegations have had no update for over {STALE_DAYS} days: ask each "
                    "delegator to confirm (still needed / close) - bulk clean-up candidates.")
    old = tot["a4"] + tot["a5"]
    if old:
        sugg.append(f"{old} were raised more than 6 months ago and are still open; {tot['a5']} are over a year old.")
    if tot["self"] and tot["open"]:
        sugg.append(f"{tot['self']} ({_pct(tot['self'], tot['open']):g}%) are self-raised: these are personal "
                    "to-dos the doer can close or cancel directly.")
    if heavy and _i(heavy[0].get("rp_open")) >= 50:
        sugg.append("Workload review: " + ", ".join(f"{names.get(str(r.get('emp')).upper())} "
                                                    f"({_i(r.get('rp_open'))})" for r in heavy[:3])
                    + " hold the most open items.")
    last3 = sum(opened_s[-3:]) - sum(closed_s[-3:])
    if any(opened_s[-3:]) or any(closed_s[-3:]):
        sugg.append(f"Last 3 months: {sum(opened_s[-3:])} opened vs {sum(closed_s[-3:])} completed - the backlog is "
                    + ("growing" if last3 > 0 else "shrinking" if last3 < 0 else "flat") + ".")
    findings = [f"Open delegations ({label}): {tot['open']}; overdue {tot['overdue']}"
                + (f", {avg_late:g} days late on average" if avg_late is not None else "")
                + f"; stale (no update > {STALE_DAYS} days) {tot['stale']}."] + sugg
    out = {"coverage": label, "as_of": now.strftime("%d %b %Y %H:%M"), "months": n_months,
           "totals": {"open": tot["open"], "overdue": tot["overdue"], "avg_days_late": avg_late,
                      "stale": tot["stale"], "self_raised": tot["self"], "with_inactive_people": tot["inactive_open"]},
           "ageing": {AGE_BUCKETS[i][2]: tot[f"a{i}"] for i in range(len(AGE_BUCKETS))},
           "findings": findings, "top_delegators": giver_rows[:10], "oldest_per_person": oldest_rows[:10],
           **({"sources_failed": failed} if failed else {})}
    if state is not None:
        labels = [b[2] for b in AGE_BUCKETS]
        series = [{"name": k[:28], "values": by_dept[k]} for k in show]
        if any(rest):
            series.append({"name": "Other departments", "values": rest})
        ml = [_mlabel(k) for k in keys]
        secs = [{"heading": "Findings and suggestions", "text": "\n".join("• " + f for f in findings)},
                {"heading": "Ageing of open delegations (since raised)",
                 "charts": [{"type": "stacked", "title": "Open delegations by age and department", "labels": labels,
                             "series": series}],
                 "table": {"columns": ["Department"] + labels + ["Total"],
                           "rows": [[k] + by_dept[k] + [sum(by_dept[k])] for k in dept_rank[:25]]}},
                {"heading": "Opened vs completed per month",
                 "charts": [{"type": "line", "title": "Delegations per month", "labels": ml,
                             "series": [{"name": "Opened", "values": opened_s},
                                        {"name": "Completed", "values": closed_s}]}],
                 "table": {"columns": ["Month", "Opened", "Completed", "Net"],
                           "rows": [[ml[i], opened_s[i], closed_s[i], opened_s[i] - closed_s[i]]
                                    for i in range(len(keys))]}},
                {"heading": "People holding the most open delegations",
                 "charts": [{"type": "hbar", "title": "Open delegations (top 15)",
                             "labels": [names.get(str(r.get("emp")).upper(), "") for r in heavy],
                             "series": [{"name": "Within time", "values": [_i(r.get("rp_open")) - _i(r.get("overdue"))
                                                                          for r in heavy]},
                                        {"name": "Overdue", "values": [_i(r.get("overdue")) for r in heavy]}]}],
                 "table": {"columns": ["Person", "Department", "Open", "Overdue", "Stale", "Self-raised", "Left?"],
                           "rows": [[names.get(str(r.get("emp")).upper(), ""), str(r.get("dept") or ""),
                                     _i(r.get("rp_open")), _i(r.get("overdue")), _i(r.get("stale")),
                                     _i(r.get("self_raised")), "yes" if _i(r.get("inactive")) else ""]
                                    for r in heavy]}},
                {"heading": "Oldest open item per person (top holders)",
                 "table": {"columns": ["Person", "Task ID", "Task", "Raised", "Age (days)", "Days late"],
                           "rows": [[x["person"], x["task_id"], x["task"], x["raised"], x["age_days"], x["days_late"]]
                                    for x in oldest_rows]}},
                {"heading": "Delegators with the most open items given to others",
                 "charts": [{"type": "hbar", "title": "Open items given (top 10)",
                             "labels": [g["delegator"] for g in giver_rows[:10]],
                             "series": [{"name": "Open given", "values": [g["open_given_to_others"]
                                                                         for g in giver_rows[:10]]}]}],
                 "table": {"columns": ["Delegator", "Open given to others", "Overdue", "Stale", "People", "Self-raised"],
                           "rows": [[g["delegator"], g["open_given_to_others"], g["overdue"], g["stale"], g["people"],
                                     g["self_raised"]] for g in giver_rows]}}]
        if inactive:
            secs.append({"heading": "Clean-up: open delegations with people who have left",
                         "table": {"columns": ["Person", "Department", "Open", "Overdue"],
                                   "rows": [[names.get(str(r.get("emp")).upper(), ""), str(r.get("dept") or ""),
                                             _i(r.get("rp_open")), _i(r.get("overdue"))]
                                            for r in sorted(inactive, key=lambda r: -_i(r.get("rp_open")))]}})
        secs.append({"heading": "How this is measured", "text": (
            "Open = status Pending or Revision (the portal's pending list). Overdue = latest target date passed. "
            f"Stale = no history entry or edit for over {STALE_DAYS} days (the 31-Oct-2026 bulk edit is ignored). "
            "Completed per month uses the history 'Completed' time. Rows created by a cross-week shift are not "
            "counted as newly opened." + (" Not available: " + "; ".join(failed) if failed else ""))})
        fname = _attach(state, _pdf("Delegation health", f"{label} · as of {out['as_of']}", secs, scope),
                        f"Delegation_health_{_safe_name(label)}_{now:%Y%m%d}.pdf")
        out["pdf"] = fname or "not attached (5 files already in this reply)"
    return out


# ═══════════════════════════════════════════════════════════════════════════
#  3. SALES TREND (Sangam)
# ═══════════════════════════════════════════════════════════════════════════
_CX_KIND = {"Cancellation Before Agreement": "Cancelled", "Cancellation After Agreement": "Cancelled",
            "Unit Resale": "Resale", "Revived from Cancellation": "Revived"}
CX_KINDS = ["Cancelled", "Transfer", "Resale", "Revived", "Other"]


def _cx_kind(r):
    st = str(r.get("cancellation_status") or "").strip()
    if st == "ERP Issue":
        return None
    if "TRANSFER" in f"{st} {r.get('cancellation_type') or ''}".upper():
        return "Transfer"
    return _CX_KIND.get(st, "Other")


def _live_by_month(sr, sbm, bc):
    """rpt_live_sales_by_month (APP.py:57542) on rows already loaded."""
    recs, pred = sr._rpt_rec_links(sbm, bc)

    def month_of(x):
        return sr._rpt_rec_month(recs[x].get("month_of_booking"), recs[x]["booking_date"]) or ""
    out = {}
    for b, r in recs.items():
        if r["bc_only"] or r.get("cancelled_at") is not None or not r["booking_date"]:
            continue
        mk = month_of(b)
        if mk >= sr.RPT_REC_FROM_MONTH and b in pred:
            root, seen = b, set()
            while root in pred and root not in seen:
                seen.add(root)
                root = pred[root]
            root_mk = month_of(root)
            if root_mk < sr.RPT_REC_FROM_MONTH:
                continue
            mk = min(mk, root_mk)
        n, v = out.get(mk, (0, 0.0))
        out[mk] = (n + 1, v + _f(r.get("total_considration")))
    return out


def _cr(v):
    return round(_f(v) / 1e7, 2)


def sales_trend(scope, project="", months=12, state=None):
    sr = _sales()
    if not sr.can_reports(scope):
        raise tasks.ScopeError("Sales reports are open only to the portal's Reports list.")
    p = str(project or "sangam").strip().lower()
    if p and "sangam" not in p and p not in ("new kolkata", "nk"):
        raise tasks.ScopeError("Only New Kolkata - Sangam is carried in the bot's sales data (Prayag is frozen "
                               "history, Triveni has its own table on the portal).")
    n_months = _months(months, 12, 36)
    keys, a = _month_keys(n_months)
    now = _now()
    DB, PID = sr.DB, sr.PID
    failed = []
    try:
        sbm, bc = sr._rpt_rec_load()
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001
        sbm, bc = [], []
        failed.append(f"bookings: {str(exc)[:140]}")
    # ERP-issue records are not real bookings / cancellations (APP.py:57337)
    latest_bc = {}
    for c in bc:
        latest_bc[_i(c.get("booking_no"))] = c
    erp = {b for b, c in latest_bc.items() if str(c.get("cancellation_status") or "").strip() == "ERP Issue"}
    gross, gross_v, cxl_sbm = Counter(), Counter(), Counter()
    for r in sbm:
        if _i(r.get("booking_no")) in erp:
            continue
        mk = sr._rpt_rec_month(r.get("month_of_booking"), r.get("booking_date"))
        if mk:
            gross[mk] += 1
            gross_v[mk] += _f(r.get("total_considration"))
        ca = _dt(r.get("cancelled_at"))
        if ca:
            cxl_sbm[f"{ca:%Y-%m}"] += 1
    live = _live_by_month(sr, sbm, bc) if sbm else {}
    cx = defaultdict(Counter)
    for c in bc:
        k = _cx_kind(c)
        cd = c.get("cancellation_date")
        if k and cd:
            cx[f"{cd:%Y-%m}" if hasattr(cd, "strftime") else str(cd)[:7]][k] += 1

    coll = {}
    for r in _run_q(f"SELECT YEAR(receipt_date) AS y, MONTH(receipt_date) AS m, COALESCE(SUM(cheque_amt),0) AS amt "
                    f"FROM {DB}.collection_receipts WHERE receipt_date >= '{a:%Y-%m-%d}' AND UPPER(project) LIKE "
                    f"'%SANGAM%' GROUP BY y, m", DB, failed, "collections", 100):
        coll[f"{_i(r.get('y')):04d}-{_i(r.get('m')):02d}"] = _f(r.get("amt"))
    demand = {}
    for r in _run_q(f"SELECT DATE_FORMAT(created_at, '%Y-%m') AS m, COUNT(*) AS rp_demands, "
                    f"COALESCE(SUM(demand_amount),0) AS amt FROM sales_collection_fms.tasks "
                    f"WHERE created_at >= '{a:%Y-%m-%d}' AND UPPER(project) LIKE '%SANGAM%' GROUP BY m",
                    "sales_collection_fms", failed, "demand (Sales Collection FMS)", 100):
        demand[r.get("m")] = (_i(r.get("rp_demands")), _f(r.get("amt")))
    agr = _run_q(f"SELECT DATE_FORMAT(booking_date, '%Y-%m') AS bm, DATE_FORMAT(agreement_date, '%Y-%m') AS am, "
                 f"COUNT(*) AS rp_agr FROM {DB}.sales_booking_master WHERE project_id = {PID} AND cancelled_at IS NULL "
                 f"AND booking_date IS NOT NULL GROUP BY bm, am", DB, failed, "agreement trend", 2000)
    stock = {str(r.get("status")): _i(r.get("n")) for r in _run_q(
        f"SELECT status, COUNT(*) AS n FROM {DB}.raw_sheet WHERE project_id = {PID} GROUP BY status", DB, failed,
        "stock today", 20)}
    snap = {}
    for label, fn in (("collection_outstanding", sr.r_collection_outstanding),
                      ("agreement_pending", sr.r_agreement_pending)):
        try:
            snap[label] = fn({}).get("summary") or {}
        except tasks.mcp_client.NotConnected:
            raise
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{label}: {str(exc)[:140]}")

    hist = sr.RPT_COLLECTION_HISTORICAL
    coll_s, coll_src = [], []
    for k in keys:
        if k in coll:
            coll_s.append(coll[k])
            coll_src.append("uploaded")
        else:
            hv = hist.get((int(k[:4]), int(k[5:])))
            coll_s.append(_f(hv[1]) if hv else 0.0)
            coll_src.append("reference" if hv else "none")
    dem_s = [demand.get(k, (0, 0.0))[1] for k in keys]
    # agreement pending at each month end (standing bookings only)
    pend_s = []
    for k in keys:
        n = 0
        for r in agr:
            bm, am = str(r.get("bm") or ""), str(r.get("am") or "")
            if bm and bm <= k and (not am or am in ("None",) or am > k):
                n += _i(r.get("rp_agr"))
        pend_s.append(n)
    # unsold stock reconstructed back from today
    left_now = stock.get("Unsold", 0) + stock.get("Not Open for Sale", 0)
    stock_s = []
    for k in keys:
        after_b = sum(v for mk, v in gross.items() if mk > k)
        after_c = sum(v for mk, v in cxl_sbm.items() if mk > k)
        stock_s.append(left_now + after_b - after_c)
    gross_s = [gross.get(k, 0) for k in keys]
    live_s = [live.get(k, (0, 0.0))[0] for k in keys]
    live_v = [live.get(k, (0, 0.0))[1] for k in keys]
    cx_s = {kind: [cx.get(k, Counter()).get(kind, 0) for k in keys] for kind in CX_KINDS}
    labels = [_mlabel(k) for k in keys]

    findings = []
    if sum(gross_s):
        best = max(range(len(keys)), key=lambda i: live_s[i])
        findings.append(f"Bookings, last {n_months} months: {sum(gross_s)} made, {sum(live_s)} still standing "
                        f"(₹{_cr(sum(live_v)):g} Cr); best month {labels[best]} ({live_s[best]}).")
        if len(keys) >= 6:
            r3, p3 = sum(live_s[-3:]), sum(live_s[-6:-3])
            findings.append(f"Last 3 months {r3} standing bookings vs {p3} in the 3 before "
                            + ("(up)." if r3 > p3 else "(down)." if r3 < p3 else "(flat)."))
    if sum(cx_s["Cancelled"]):
        findings.append(f"Cancellations: {sum(cx_s['Cancelled'])} (+{sum(cx_s['Transfer'])} transfers, "
                        f"{sum(cx_s['Resale'])} resales); {_pct(sum(cx_s['Cancelled']), sum(gross_s)) or 0:g}% of "
                        "bookings made in the period.")
    if any(coll_s):
        findings.append(f"Collections ₹{_cr(sum(coll_s)):g} Cr in the period"
                        + (f" against ₹{_cr(sum(dem_s)):g} Cr of demand intimated through the Sales Collection FMS."
                           if any(dem_s) else "."))
    co = snap.get("collection_outstanding") or {}
    if co:
        findings.append(f"Today: demand raised ₹{co.get('demand_raised')}, outstanding ₹{co.get('outstanding')}.")
    ap = snap.get("agreement_pending") or {}
    if ap:
        findings.append(f"Agreement not done: {ap.get('agreement_not_done')} of {ap.get('total_sold')} sold units "
                        + (f"(net ₹{str(ap.get('amount_to_receive'))[1:]} advance over what is due)."
                           if str(ap.get("amount_to_receive") or "").startswith("-")
                           else f"(₹{ap.get('amount_to_receive')} to receive in all)."))
    if stock:
        findings.append(f"Inventory left today: {left_now} units ({stock.get('Unsold', 0)} unsold + "
                        f"{stock.get('Not Open for Sale', 0)} not open for sale); {stock_s[0]} at the end of "
                        f"{labels[0]} (reconstructed).")
    if not findings:
        findings.append("No sales data could be read for the period.")
    out = {"project": "New Kolkata - Sangam", "months": n_months, "period": f"{labels[0]} - {labels[-1]}",
           "as_of": now.strftime("%d %b %Y %H:%M"), "findings": findings,
           "monthly": [{"month": labels[i], "bookings_made": gross_s[i], "bookings_standing": live_s[i],
                        "cancelled": cx_s["Cancelled"][i], "collections_cr": _cr(coll_s[i]),
                        "demand_cr": _cr(dem_s[i]), "agreement_pending": pend_s[i], "inventory_left": stock_s[i]}
                       for i in range(len(keys))],
           **({"sources_failed": failed} if failed else {})}
    if state is not None:
        secs = [{"heading": "Findings", "text": "\n".join("• " + f for f in findings)},
                {"heading": "Bookings per month",
                 "text": "Made = every booking in its month (ERP-issue records dropped). Standing = still standing "
                         "today, in its original month (the Sales Consolidated report's figure).",
                 "charts": [{"type": "line", "title": "Bookings", "labels": labels,
                             "series": [{"name": "Made", "values": gross_s}, {"name": "Standing", "values": live_s}]},
                            {"type": "bar", "title": "Standing booking value (₹ Cr)", "labels": labels,
                             "series": [{"name": "₹ Cr", "values": [_cr(v) for v in live_v]}]}],
                 "table": {"columns": ["Month", "Made", "Value made (₹ Cr)", "Standing", "Value standing (₹ Cr)"],
                           "rows": [[labels[i], gross_s[i], _cr(gross_v.get(keys[i], 0)), live_s[i], _cr(live_v[i])]
                                    for i in range(len(keys))]}},
                {"heading": "Cancellations per month",
                 "charts": [{"type": "stacked", "title": "Cancellation records by kind", "labels": labels,
                             "series": [{"name": k, "values": cx_s[k]} for k in CX_KINDS if any(cx_s[k])]}],
                 "table": {"columns": ["Month"] + CX_KINDS,
                           "rows": [[labels[i]] + [cx_s[k][i] for k in CX_KINDS] for i in range(len(keys))]}},
                {"heading": "Collections vs demand",
                 "text": "Collections = receipts uploaded on the portal (a month with no upload shows the frozen "
                         "reference figure). Demand = demand intimations raised in the Sales Collection FMS that "
                         "month." + (f" Today: total demand raised ₹{co.get('demand_raised')}, outstanding "
                                     f"₹{co.get('outstanding')}." if co else ""),
                 "charts": [{"type": "line", "title": "₹ Cr per month", "labels": labels,
                             "series": [{"name": "Collections", "values": [_cr(v) for v in coll_s]},
                                        {"name": "Demand", "values": [_cr(v) for v in dem_s]}]}],
                 "table": {"columns": ["Month", "Collections (₹ Cr)", "Source", "Demand (₹ Cr)", "Demands raised"],
                           "rows": [[labels[i], _cr(coll_s[i]), coll_src[i], _cr(dem_s[i]),
                                     demand.get(keys[i], (0, 0))[0]] for i in range(len(keys))]}},
                {"heading": "Agreement pending at month end",
                 "text": "Standing bookings with no agreement date at each month end (bookings cancelled since are "
                         "not counted)." + (f" Today: {ap.get('agreement_not_done')} of {ap.get('total_sold')} sold "
                                            f"units, ₹{ap.get('amount_not_done')} of agreement value not done."
                                            if ap else ""),
                 "charts": [{"type": "line", "title": "Agreement pending", "labels": labels,
                             "series": [{"name": "Pending", "values": pend_s}]}],
                 "table": {"columns": ["Month", "Agreement pending"],
                           "rows": [[labels[i], pend_s[i]] for i in range(len(keys))]}},
                {"heading": "Unsold stock (inventory left) at month end",
                 "text": "Today's figure is from the Raw Sheet (Unsold + Not Open for Sale). Earlier months are "
                         "reconstructed: today's stock + bookings made since - cancellations since. Units moved in "
                         "or out of 'Not Open for Sale' are not dated, so treat as an estimate.",
                 "charts": [{"type": "line", "title": "Inventory left (units)", "labels": labels,
                             "series": [{"name": "Units", "values": stock_s}]},
                            {"type": "pie", "title": "Raw Sheet today", "labels": list(stock),
                             "series": [{"name": "Units", "values": list(stock.values())}]}],
                 "table": {"columns": ["Month", "Inventory left"],
                           "rows": [[labels[i], stock_s[i]] for i in range(len(keys))]}}]
        if failed:
            secs.append({"heading": "Not available", "text": "\n".join(failed)})
        fname = _attach(state, _pdf("Sales trend - New Kolkata Sangam", f"{out['period']} · as of {out['as_of']}",
                                    secs, scope), f"Sales_trend_Sangam_{now:%Y%m%d}.pdf")
        out["pdf"] = fname or "not attached (5 files already in this reply)"
    return out


# ── plug-in contract ────────────────────────────────────────────────────────
def _sales_ok(scope):
    return _sales().can_reports(scope)


TOOLS = [
    {"name": "report_fms_performance", "who": "all",
     "description": "PDF process report for ONE FMS (FMS Engine) over N months: tasks raised / completed / cancelled "
                    "per month, raise-to-completion cycle time (median, p80) trend, per step allowed TAT vs actual "
                    "time (avg, median, p80), on-time %, returns (sent back), who does / holds each step, pending "
                    "now by step, cancellation rate and reasons, and the 3 slowest steps with what drives them. "
                    "Whole FMS for full access and the FMS's viewers / super users; others see their team's part. "
                    "If it returns need_choice, ask which FMS was meant.",
     "input_schema": {"type": "object", "properties": {
         "fms": {"type": "string", "description": "FMS name as the asker said it, or its fms_key."},
         "months": {"type": "integer", "description": "How many months back (1-24, default 6)."}},
         "required": ["fms"], "additionalProperties": False}},
    {"name": "report_delegation_health", "who": "all",
     "description": "PDF health report of open delegations: ageing buckets stacked by department, overdue and "
                    "average days late, stale ones (no update > 60 days), oldest open item per person, opened vs "
                    "completed per month, delegators with most open items given, items with people who have left, "
                    "and clean-up suggestions. Full access: whole company; others: their own team.",
     "input_schema": {"type": "object", "properties": {
         "scope_filter": {"type": "string", "description": "'company' (default for full access), 'team', 'me', a "
                                                           "person's name / code, or 'department <name>'."},
         "months": {"type": "integer", "description": "Months of opened/completed trend (1-24, default 12)."}},
         "additionalProperties": False}},
    {"name": "report_sales_trend", "who": _sales_ok,
     "description": "PDF sales trend for New Kolkata - Sangam, month by month: bookings made and still standing "
                    "(count, value), cancellations by kind, collections vs demand, agreement pending, unsold "
                    "inventory (reconstructed), with charts and today's snapshot. Same data and access list as "
                    "the portal's sales reports.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "Only 'Sangam' is carried (default)."},
         "months": {"type": "integer", "description": "How many months back (1-36, default 12)."}},
         "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "report_fms_performance":
        return fms_performance(scope, args.get("fms", ""), args.get("months") or 6, state)
    if name == "report_delegation_health":
        return delegation_health(scope, args.get("scope_filter", ""), args.get("months") or 12, state)
    if name == "report_sales_trend":
        return sales_trend(scope, args.get("project", ""), args.get("months") or 12, state)
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
