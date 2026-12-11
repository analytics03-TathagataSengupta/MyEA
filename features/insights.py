"""
Management insights (owner's users, Dec 2026): "biggest bottleneck in our
organization ... backed by proper data", "top and needs-support team members
and why", "how many labour creations were raised in the last 3 months",
"pending WO / PO release steps raised by X", "separate library wise".

Three read-only tools:

  insight_bottlenecks     every pending item of the Master Pending & Complete
                          dashboard's sources, grouped by (source, step) and
                          ranked by delay load = sum of days overdue
                          (= pending overdue x average days overdue), with who
                          holds them, the trend and a data-derived hint.
  insight_team_scorecard  per person over a period: due, done, on time, late,
                          not done, pending / overdue now, oldest; ranked, top
                          3 and "needs support" 3 with the reasons from data.
  insight_counts          flexible counts over one or more FMS (or delegation /
                          support tickets): raised in a period, by status,
                          raised by, grouped by library / project / stage /...
                          with the rows on request.

DEFINITIONS (New Intrasite V2/APP.py):
  Pending sources   _pc_fetch_all_sources :32799 -> every FMS `tasks` schema
                    (_pc_fetch_pending_db :31476, EXCLUDED_DBS :29638,
                    PC_PENDING_WHERE :30893), Support Ticket :31625, ERP Bill /
                    Billing Data :31759, Checklist :31852, Gate In/Out :31942,
                    RFI :32016; inactive doers dropped (_pc_drop_inactive
                    :31453); deadline before 1 Apr 2026 dropped
                    (PC_MIN_DEADLINE, _build_pc_dashboard_data :33088). The
                    fetchers are features.pc_desk's copies of these.
                    + open Delegations (not on that dashboard; latest row per
                    task, not Complete / Cancel, as tasks.py reads them).
  Overdue           deadline passed (checklist: its day passed), APP.py :33018.
  Step completions  FMS Engine schemas' task_updates rows with actual_time, the
                    doer resolved per row the EM Report's way
                    (_em_stage_doer_expr :5001, candidates submit_id,
                    submit_emp_id, actual_emp_id, emp_id), cancelled / stopped
                    transitions, parallel joins and link steps left out
                    (_em_stage_cancel_clause :5263, _em_stage_source_meta
                    :5179). On time = actual_time <= the row's planned_end_time
                    (the EM Report uses the deadline before any PC follow-up,
                    _em_stage_due :5169; the bot does not read pc_followup
                    here). Legacy (non-engine) FMS completions are not counted.
  Checklist / Delegation / Ticket done and late: tasks.py's EM Report rules
                    (APP._em_pct :3975 for the WND ratios).
  Budget head       PC_BUDGET_HEAD_COLS :34015.

Access: whole-company figures only for the full-access list
(scope.all_access); everyone else gets only items whose doer (or, for
counts, raiser or doer) is inside their scope (scope.codes).
"""

import re
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

import tasks

NAME = "insights"
PROMPT = (
    "- Insights (read-only analytics): insight_bottlenecks for 'biggest bottleneck / where is work stuck / how "
    "to debottleneck' (ranked steps with who holds them, trend, how-to-clear hints, and only the money impact "
    "the data can show: say plainly what cannot be measured); insight_team_scorecard for 'best / weakest "
    "performers and why' (call the bottom group 'needs support', never 'worst'; give the numbers and causes); "
    "insight_counts for 'how many X raised / pending / by Y, group by library / project / stage', "
    "details=true for the task lines. Non-full-access askers see only their own team.")

CACHE_SNAPSHOT_S = 300
CACHE_META_S = 3600
CACHE_DONE_S = 600
MIN_DUE_TO_RANK = 5

_COLL = "COLLATE utf8mb4_general_ci"
_CODE = re.compile(r"^[A-Z]{2}[0-9]{4,6}$")
_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_STEP = re.compile(r"^[A-Za-z0-9_]{1,20}$")
_lock = threading.Lock()


def _pc():
    """features.pc_desk: its copies of the Master Pending dashboard fetchers."""
    from features import pc_desk
    return pc_desk


def _t(expr):
    return tasks._txt(expr)


def _dt(v):
    if v in (None, "", "None"):
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    return tasks._d(v)


def _int(v):
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else None


def _safe_text(s, n=60):
    """Free text that may reach SQL inside LIKE '%...%': letters, digits and a
    few separators only, never a quote or backslash."""
    return re.sub(r"[^A-Za-z0-9 .&/\-]", "", str(s or "")).strip()[:n]


def _chunks(seq, n=300):
    seq = list(seq)
    return [seq[i:i + n] for i in range(0, len(seq), n)]


def _sql_dt(d, end=False):
    return f"'{d:%Y-%m-%d} {'23:59:59' if end else '00:00:00'}'"


# ── periods ─────────────────────────────────────────────────────────────────
PERIODS = ("today", "yesterday", "this_week", "last_week", "this_month", "last_month", "last_7_days",
           "last_30_days", "last_90_days", "last_3_months", "last_6_months", "this_fy", "all", "range")


def _months_back(d, n):
    y, m = d.year, d.month - n
    while m <= 0:
        m += 12
        y -= 1
    last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m, min(d.day, last))


def window(period, date_from=None, date_to=None, default="last_30_days", max_days=366):
    """(first_day, last_day, label); (None, None, 'all time') for 'all'."""
    today = tasks.now().date()
    p = str(period or default).strip().lower().replace(" ", "_").replace("-", "_")
    m = re.fullmatch(r"last_(\d{1,3})_days?", p)
    if p == "all":
        return None, None, "all time"
    if m:
        a, b = today - timedelta(days=max(1, int(m.group(1))) - 1), today
    elif p in ("last_3_months", "last_6_months"):
        a, b = _months_back(today, 3 if p == "last_3_months" else 6) + timedelta(days=1), today
    elif p == "this_fy":
        a, b = date(today.year if today.month >= 4 else today.year - 1, 4, 1), today
    elif p == "range":
        try:
            a = date.fromisoformat(str(date_from))
            b = date.fromisoformat(str(date_to or date_from))
        except ValueError:
            raise tasks.ScopeError("Give the dates as YYYY-MM-DD.")
        if b < a:
            a, b = b, a
    else:
        try:
            a, b, _ = tasks.period_range(p)
        except tasks.ScopeError:
            raise tasks.ScopeError("period must be one of: " + ", ".join(PERIODS) + " (or last_N_days).")
    if (b - a).days + 1 > max_days:
        raise tasks.ScopeError(f"Please ask for at most {max_days} days at a time.")
    return a, b, f"{a:%d %b %Y}" + ("" if a == b else f" – {b:%d %b %Y}")


# ── reference data (cached) ─────────────────────────────────────────────────
_meta = {}


def _cached(key, ttl, fn):
    with _lock:
        hit = _meta.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        _meta[key] = (time.time(), val)
    return val


def fms_defs():
    """FMS Engine definitions: [{fms_key, task_db, title}] (alcovedb_2024.fms_definition)."""
    return _cached("defs", CACHE_META_S, lambda: [
        {"fms_key": r.get("fms_key"), "task_db": r.get("task_db"), "title": (r.get("title") or "").strip()}
        for r in tasks._q("SELECT fms_key, task_db, title FROM alcovedb_2024.fms_definition WHERE is_view = 1 "
                          "ORDER BY fms_id", limit=500)
        if _IDENT.match(str(r.get("task_db") or ""))])


LEGACY_TITLES = {"requisition_issue": "Requisition / Issue (Process Sheet)", "help_slip": "Help Slip"}


def _title_of(db, row_name=""):
    if db in LEGACY_TITLES and not row_name:
        return LEGACY_TITLES[db]
    titles = [d["title"] for d in fms_defs() if d["task_db"] == db]
    if row_name and str(row_name).strip() not in ("", "None", "NULL"):
        return str(row_name).strip()
    return titles[0] if titles else db


def fms_steps():
    """{(task_db, STEP): {title, type, doer_rule, backups, tat}} of every
    engine FMS's current version (alcovedb_2024.fms_step)."""
    def load():
        rows = tasks._q(
            "SELECT d.task_db, UPPER(TRIM(s.step_code)) AS code, s.title, s.type, s.doer_rule, "
            "s.secondary_emp_codes AS backups, s.tat_value, s.tat_unit "
            "FROM alcovedb_2024.fms_step s JOIN alcovedb_2024.fms_definition d "
            "ON d.fms_id = s.fms_id AND s.version = d.current_version WHERE s.is_view = 1", limit=5000)
        out = {}
        for r in rows:
            out.setdefault((r.get("task_db"), r.get("code")), {
                "title": (r.get("title") or "").strip()[:120], "type": r.get("type"),
                "doer_rule": r.get("doer_rule"), "backups": (r.get("backups") or "").strip(),
                "tat": (f"{float(r['tat_value']):g} {r.get('tat_unit') or 'hours'}"
                        if r.get("tat_value") not in (None, "") else "")})
        return out
    return _cached("steps", CACHE_META_S, load)


_people_cache = {}


def people(codes):
    """{code: {name, department, hod, rdoer, active}}: work fields only."""
    want = sorted({str(c).strip().upper() for c in codes if _CODE.match(str(c or "").strip().upper())})
    now = time.time()
    missing = [c for c in want if c not in _people_cache or now - _people_cache[c][0] > CACHE_META_S]
    for part in _chunks(missing):
        lst = ",".join(f"'{c}'" for c in part)
        for r in tasks._q("SELECT Emp_Code, Person_Accountable AS name, Department, HOD_ID, Reporting_DOER_id, "
                          f"STATUS FROM alcovedb_2024.Employee_Master WHERE Emp_Code IN ({lst})", limit=len(part) + 20):
            c = str(r.get("Emp_Code") or "").strip().upper()
            _people_cache[c] = (now, {
                "name": (r.get("name") or "").strip() or c, "department": (r.get("Department") or "").strip(),
                "hod": str(r.get("HOD_ID") or "").strip().upper(),
                "rdoer": str(r.get("Reporting_DOER_id") or "").strip().upper(),
                "active": str(r.get("STATUS") or "").strip().upper() != "INACTIVE"})
        for c in part:
            _people_cache.setdefault(c, (now, {"name": c, "department": "", "hod": "", "rdoer": "", "active": True}))
    return {c: _people_cache[c][1] for c in want if c in _people_cache}


def _name(info, code):
    if code == "AUDITOR":
        return "Auditor"
    return (info.get(code) or {}).get("name") or code or "(no doer)"


# ── who is in the picture ───────────────────────────────────────────────────
def resolve_fuzzy(scope, who):
    """tasks.resolve_people, and when a name has no exact match, the closest
    spelling (difflib ratio >= 0.85) among active people sharing any word (e.g. 'Khushboo Dhanuka' -> roster 'Khusboo Dhanuka'), inside the
    asker's scope. Returns (codes, matched name or None)."""
    try:
        return tasks.resolve_people(scope, who), None
    except tasks.ScopeError:
        words = [w for w in re.sub(r"[^A-Za-z ]", " ", str(who or "")).split() if len(w) >= 3]
        if not words:
            raise
        import difflib
        like = " OR ".join(f"Person_Accountable LIKE '%{w}%'" for w in words[:4])
        where = "" if scope.all_access else f"AND Emp_Code IN ({tasks._in_list(scope.codes)})"
        rows = tasks._q("SELECT Emp_Code, Person_Accountable AS name FROM alcovedb_2024.Employee_Master "
                        f"WHERE UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE' AND ({like}) {where}", limit=300)
        want = " ".join(words).lower()
        best = {}
        for r in rows:
            name = re.sub(r"\s+", " ", str(r.get("name") or "").strip())
            score = difflib.SequenceMatcher(None, want, name.lower()).ratio()
            c = str(r.get("Emp_Code") or "").strip().upper()
            if score >= 0.85 and tasks._CODE_RE.match(c):
                best.setdefault(name, [score, set()])[1].add(c)
                best[name][0] = max(best[name][0], score)
        if len(best) != 1:
            raise
        name, (_, codes) = next(iter(best.items()))
        return sorted(codes), name


def team_under(scope, under, relation="either"):
    """Active employees whose HOD_ID (relation 'hod'), Reporting_DOER_id
    ('reporting') or either is the named person. Non-full askers: only inside
    their own scope."""
    heads, _ = resolve_fuzzy(scope, under)
    info = people(heads)
    names = {re.sub(r"\s+", " ", (info.get(c) or {}).get("name", c).lower()) for c in heads}
    if len(names) > 1:
        raise tasks.ScopeError("Several people match '" + str(under) + "': " +
                               ", ".join(sorted({(info.get(c) or {}).get('name', c) for c in heads})) +
                               ". Please give the full name or the code.")
    lst = tasks._in_list(heads)
    cols = {"hod": ["HOD_ID"], "reporting": ["Reporting_DOER_id"]}.get(relation, ["HOD_ID", "Reporting_DOER_id"])
    where = " OR ".join(f"UPPER(TRIM({c})) {_COLL} IN ({lst})" for c in cols)
    team = tasks._codes_where(f"({where})") - set(heads)
    if not scope.all_access:
        team &= scope.codes
    if not team:
        raise tasks.ScopeError(f"No active team members found under {sorted(names)[0].title()}"
                               + ("" if scope.all_access else " within what you may see") + ".")
    return sorted(team), (info.get(heads[0]) or {}).get("name", heads[0])


def _department_codes(scope, department):
    dep = _safe_text(department, 40)
    if len(dep) < 2:
        raise tasks.ScopeError("Give the department name.")
    codes = tasks._codes_where(f"Department LIKE '%{dep}%'")
    if not scope.all_access:
        codes &= scope.codes
    if not codes:
        raise tasks.ScopeError(f"No active employees in a department like '{dep}'"
                               + ("" if scope.all_access else " within what you may see") + ".")
    return sorted(codes)


# ── the pending snapshot (Master Pending dashboard sources + delegations) ──
_snap = {"at": 0.0, "data": None}
_snap_lock = threading.Lock()


def _fetch_delegations():
    plan = ("CAST(GREATEST(COALESCE(d.first_complete_date,'1000-01-01 00:00:00'),"
            "COALESCE(d.second_complete_date,'1000-01-01 00:00:00'),"
            "COALESCE(d.third_complete_date,'1000-01-01 00:00:00')) AS DATETIME)")
    rows = tasks._q(f"""
        SELECT d.task_id, UPPER(TRIM(d.emp_code)) AS doer_code, d.task_name, d.created_at, {plan} AS planned
          FROM alcovedb_2024.delegation_tasks d
          JOIN (SELECT MAX(id) AS mid FROM alcovedb_2024.delegation_tasks GROUP BY task_id) L ON L.mid = d.id
         WHERE d.status IN ('Pending', 'Revision') AND {plan} >= '{tasks.EM_START:%Y-%m-%d}'""", limit=8000)
    # Open = Pending / Revision as on the portal's pending list (APP.py:15984);
    # 'Shifted' rows are retired by a cross-week shift (APP.py:4451).
    return [{"source_db": "delegation", "task_id": r.get("task_id"), "task_name": r.get("task_name"),
             "current_stage": "", "planned_end_time": r.get("planned"), "created_at": r.get("created_at"),
             "fms_name": "Delegation", "doer_code": r.get("doer_code")} for r in rows]


def _kind(src_db, fms_name):
    pc = _pc()
    if src_db == "delegation":
        return "Delegation"
    if src_db == pc.PC_ERP_BILL_DB:
        return fms_name or "ERP Bill"
    if src_db in pc.SOURCE_LABEL:
        return pc.SOURCE_LABEL[src_db]
    return "FMS"


def snapshot(force=False):
    """Every pending item right now, company-wide, normalized; cached 5 min.
    {"as_of", "items": [...], "failed": [...]}"""
    with _snap_lock:
        if not force and _snap["data"] is not None and time.time() - _snap["at"] < CACHE_SNAPSHOT_S:
            return _snap["data"]
    pc = _pc()
    raw, failed = [], []
    try:
        rows, errs = pc._fetch_fms()
        raw += rows
        failed += errs
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001 - one source failing must not hide the rest
        failed.append(f"FMS: {str(exc)[:120]}")
    for label, fn in (("Support Ticket", pc._fetch_tickets), ("Checklist", pc._fetch_checklist),
                      ("ERP Bill", pc._fetch_erp_bill), ("Gate In/Out", pc._fetch_gate), ("RFI", pc._fetch_rfi),
                      ("Delegation", _fetch_delegations)):
        try:
            raw += fn()
        except tasks.mcp_client.NotConnected:
            raise
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{label}: {str(exc)[:120]}")
    inactive = pc._inactive()
    t_now = tasks.now().replace(tzinfo=None)
    items = []
    for r in raw:
        tid = str(r.get("task_id") or "").strip()
        if not tid:
            continue
        doers = tuple(sorted({p.strip().upper() for p in str(r.get("doer_code") or "").split(",") if p.strip()}))
        if doers and set(doers) <= inactive:
            continue
        deadline = _dt(r.get("planned_end_time")) or _dt(r.get("first_planned"))
        if deadline and deadline.date() < pc.PC_MIN_DEADLINE:
            continue
        src = str(r.get("source_db") or "")
        kind = _kind(src, r.get("fms_name"))
        stage = str(r.get("current_stage") or "").strip()
        if kind == "Checklist":
            over = (t_now.date() - deadline.date()).days if deadline and deadline.date() < t_now.date() else None
        else:
            over = (t_now - deadline).total_seconds() / 86400 if deadline and deadline < t_now else None
        items.append({"kind": kind, "source": _title_of(src, r.get("fms_name")) if kind == "FMS" else kind,
                      "db": src, "task_id": tid, "task": str(r.get("task_name") or "").strip()[:100] or "(no name)",
                      "stage": stage, "doers": doers, "deadline": deadline, "created": _dt(r.get("created_at")),
                      "days_over": round(over, 1) if over is not None else None})
    data = {"as_of": t_now, "items": items, "failed": failed}
    with _snap_lock:
        _snap.update(at=time.time(), data=data)
    return data


def _visible(scope, items, codes=None):
    """Items whose doer is in `codes` (when given) and, for a non-full asker,
    in their scope."""
    allowed = None if scope.all_access else set(scope.codes)
    if codes is not None:
        allowed = set(codes) if allowed is None else allowed & set(codes)
    if allowed is None:
        return list(items)
    return [it for it in items if set(it["doers"]) & allowed]


# ── FMS step completions (engine task_updates, EM Report doer rules) ───────
_tu = {"at": 0.0, "cols": {}}
DOER_CANDIDATES = ("submit_id", "submit_emp_id", "actual_emp_id", "emp_id")     # APP.py:4998


def _engine_dbs():
    pc = _pc()
    return sorted({d["task_db"] for d in fms_defs()
                   if pc._db_ok(d["task_db"]) and d["task_db"].lower() not in ("form_12bb",)})


def _tu_columns():
    """{engine schema: {task_updates columns}}, cached an hour (direct MySQL:
    one INFORMATION_SCHEMA read; MCP: describe_table per schema)."""
    with _lock:
        if time.time() - _tu["at"] < CACHE_META_S and _tu["cols"]:
            return _tu["cols"]
    import config
    import db_direct
    dbs = _engine_dbs()
    out = {}
    if config.DATA_SOURCE != "mcp" and db_direct.configured():
        try:
            lst = ",".join(f"'{d}'" for d in dbs)
            for r in db_direct.query("SELECT TABLE_SCHEMA AS s, COLUMN_NAME AS c FROM INFORMATION_SCHEMA.COLUMNS "
                                     f"WHERE TABLE_NAME = 'task_updates' AND TABLE_SCHEMA IN ({lst})", limit=20000):
                out.setdefault(r["s"], set()).add(r.get("c"))
        except db_direct.DirectDBError:
            out = {}
    if not out:
        def cols_of(db):
            try:
                d = tasks.mcp_client.call_tool("describe_table", {"database": db, "table": "task_updates"}) or {}
                return db, {c.get("name") for c in d.get("columns", [])}
            except tasks.mcp_client.NotConnected:
                raise
            except Exception:  # noqa: BLE001
                return db, set()
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(3) as ex:
            out = {db: cols for db, cols in ex.map(cols_of, dbs) if cols}
    with _lock:
        _tu.update(at=time.time(), cols=out)
    return out


def _link_steps():
    """{task_db: {link step codes}} (APP.py _em_stage_source_meta :5214)."""
    out = {}
    for (db, code), s in fms_steps().items():
        if s.get("type") == "link" and code and _STEP.match(code):
            out.setdefault(db, set()).add(code)
    return out


def _done_branch(db, cols, a, b, links):
    if not {"planned_end_time", "actual_time", "from_stage"} <= cols:
        return None
    doers = [c for c in DOER_CANDIDATES if c in cols]
    if not doers:
        return None
    case = "CASE " + " ".join(
        f"WHEN UPPER(TRIM({_t(f'u.`{c}`')})) REGEXP '^[A-Z]{{2}}[0-9]{{4,6}}$' THEN UPPER(TRIM({_t(f'u.`{c}`')}))"
        for c in doers) + " END"
    where = [f"u.actual_time >= {_sql_dt(a)}", f"u.actual_time <= {_sql_dt(b, True)}", f"({case}) IS NOT NULL",
             "NOT (UPPER(TRIM(COALESCE(u.from_stage, ''))) = 'PARALLEL' "
             "OR UPPER(TRIM(COALESCE(u.from_stage, ''))) LIKE '%\\_JOIN')"]
    if "to_stage" in cols:
        where.append("(u.to_stage IS NULL OR LOWER(TRIM(u.to_stage)) NOT IN "
                     "('canceled','cancelled','cancel','stop','rejected'))")
    if links.get(db):
        where.append("UPPER(TRIM(COALESCE(u.from_stage, ''))) NOT IN (" +
                     ",".join(f"'{c}'" for c in sorted(links[db])) + ")")
    return (f"SELECT {_t(repr(db))} AS db, {_t('UPPER(TRIM(u.from_stage))')} AS step, {case} AS doer, "
            f"COUNT(*) AS n, SUM(u.actual_time <= u.planned_end_time) AS on_time "
            f"FROM `{db}`.`task_updates` u WHERE {' AND '.join(where)} GROUP BY step, doer")


def fms_completions(a, b):
    """[{db, step, doer, n, on_time}] of FMS Engine steps finished a..b
    (dates, both included), every doer; cached 10 minutes."""
    def load():
        cols = _tu_columns()
        links = _link_steps()
        branches = [br for db in sorted(cols) if (br := _done_branch(db, cols[db], a, b, links))]
        rows, failed = _pc()._union(branches)
        return [{"db": r.get("db"), "step": r.get("step"), "doer": r.get("doer"), "n": _int(r.get("n")),
                 "on_time": _int(r.get("on_time"))} for r in rows], failed
    return _cached(f"done|{a}|{b}", CACHE_DONE_S, load)


# ── 1. bottlenecks ──────────────────────────────────────────────────────────
def _hints(g, days, step_def, info):
    out = []
    n = g["pending"]
    if g["unassigned"]:
        out.append(f"{g['unassigned']} item(s) have no doer on record: assign one.")
    if g["holders"] and n >= 5:
        code, k = g["holders"].most_common(1)[0]
        share = k / n
        if share >= 0.6 and code:
            no_backup = step_def and step_def.get("doer_rule") in ("fixed", None) and not step_def.get("backups")
            out.append(f"{_name(info, code)} holds {round(share * 100)}% ({k} of {n})"
                       + ("; the step has no backup doer set in the FMS" if no_backup else "")
                       + ": add a backup / pool doer or share the load.")
    if g.get("done_last") is not None:
        if g["done_last"] == 0 and n >= 3:
            out.append(f"Nothing was completed at this step in the last {days} days: check what blocks it "
                       "(missing input, approval, vendor reply).")
        elif g.get("days_to_clear") and g["days_to_clear"] > days:
            out.append(f"At the current pace ({g['done_last']} done in {days} days) the backlog needs about "
                       f"{g['days_to_clear']} days: add capacity or set priorities.")
        if g["done_last"] >= 5 and (g.get("on_time_pct_last") or 0) < 50:
            out.append(f"Only {g['on_time_pct_last']}% of the last {g['done_last']} completions met the deadline: "
                       "review the time allowed" + (f" ({step_def['tat']})" if step_def and step_def.get("tat") else "")
                       + " or the doer's load.")
        if g.get("done_prev") and g["done_last"] < 0.7 * g["done_prev"]:
            out.append(f"Completions fell from {g['done_prev']} to {g['done_last']} versus the previous {days} days.")
    if g["over_30"] and g["over_30"] * 2 >= max(1, g["overdue"]):
        out.append(f"{g['over_30']} item(s) are over 30 days overdue: review them for closure / cancellation "
                   "or escalate.")
    if not out:
        out.append(f"Follow up the oldest items first (oldest {g['oldest_days']} days overdue).")
    return out[:4]


def _money(scope):
    """What the data can say about money tied up in pending work."""
    if not scope.all_access:
        return {"note": "Money figures are shown only on the whole-company view (full access)."}
    out = {"measured": [], "not_measurable": [
        "WO requisitions (fms_amendment_requisition_*) record no amount, so pending WO value cannot be measured.",
        "Bill amounts are not in the bot's bill data (bill_erp_data.task_updates), so the cash held by pending "
        "bills cannot be measured; their count and age are above.",
        "Profit impact itself (cost of delay, idle labour, price escalation) is not recorded anywhere in the "
        "portal data; only these proxies can be shown."]}
    try:
        num = "'^[0-9]+([.][0-9]+)?$'"
        rows = tasks._q(
            "SELECT TRIM(t.current_stage) AS stage, COUNT(*) AS n, "
            f"SUM(TRIM(t.price) REGEXP {num} AND TRIM(t.total_approved_qty) REGEXP {num}) AS priced, "
            f"SUM(CASE WHEN TRIM(t.price) REGEXP {num} AND TRIM(t.total_approved_qty) REGEXP {num} "
            "THEN CAST(TRIM(t.price) AS DECIMAL(18,2)) * CAST(TRIM(t.total_approved_qty) AS DECIMAL(18,3)) END) AS value "
            "FROM fms_purchase_26.tasks t WHERE LOWER(t.status) = 'pending' AND t.is_view = 1 "
            "AND COALESCE(t.current_stage, '') NOT IN ('Completed', 'Estimation') "
            "AND UPPER(TRIM(COALESCE(t.current_stage, ''))) <> 'STOP' GROUP BY stage ORDER BY value DESC",
            database="fms_purchase_26", limit=100)
        steps = fms_steps()
        total = sum(float(r.get("value") or 0) for r in rows)
        out["measured"].append({
            "what": "Purchase FMS: pending items, recorded price x approved quantity (only where both are recorded)",
            "total_rupees": round(total), "items": sum(_int(r.get("n")) for r in rows),
            "items_with_price": sum(_int(r.get("priced")) for r in rows),
            "by_step": [{"step": r.get("stage"), "title": (steps.get(("fms_purchase_26", str(r.get("stage") or "").upper()))
                                                           or {}).get("title"),
                         "items": _int(r.get("n")), "with_price": _int(r.get("priced")),
                         "value_rupees": round(float(r.get("value") or 0))} for r in rows[:8]]})
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001
        out["not_measurable"].insert(0, f"Purchase value could not be read: {str(exc)[:100]}")
    return out


def bottlenecks(scope, under="", department="", source="", days=30, top=8, state=None):
    days = max(7, min(int(days or 30), 90))
    top = max(3, min(int(top or 8), 20))
    snap = snapshot()
    codes = None
    label = "whole company" if scope.all_access else "your team (people you may see)"
    if under:
        codes, head = team_under(scope, under)
        label = f"team under {head} ({len(codes)} people)"
    items = _visible(scope, snap["items"], codes)
    info = people({c for it in items for c in it["doers"]})
    if department:
        dep = _safe_text(department, 40).lower()
        items = [it for it in items if any(dep in (info.get(c) or {}).get("department", "").lower() for c in it["doers"])]
        label += f", department like '{dep}'"
    if source:
        s = source.strip().lower()
        items = [it for it in items if s in it["source"].lower() or s in it["kind"].lower() or s == it["db"].lower()]
        label += f", source like '{source.strip()}'"
    # whose step completions count for the trend: the same people as the items
    allowed = set(codes) if codes is not None else (None if scope.all_access else set(scope.codes))
    if allowed is not None and not scope.all_access:
        allowed &= set(scope.codes)

    today = tasks.now().date()
    last_a, prev_a = today - timedelta(days=days - 1), today - timedelta(days=2 * days - 1)
    prev_b = last_a - timedelta(days=1)
    done_failed = []
    try:
        done_last, f1 = fms_completions(last_a, today)
        done_prev, f2 = fms_completions(prev_a, prev_b)
        done_failed = f1 + f2
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001
        done_last, done_prev = None, None
        done_failed = [f"FMS completions: {str(exc)[:120]}"]
    if department and done_last is not None:
        dep = _safe_text(department, 40).lower()
        dept_codes = {c for c, p in people({r["doer"] for r in done_last + done_prev}).items()
                      if dep in p.get("department", "").lower()}
        allowed = dept_codes if allowed is None else allowed & dept_codes

    def flow(rows):
        out = defaultdict(lambda: [0, 0])
        for r in rows or []:
            if allowed is not None and r["doer"] not in allowed:
                continue
            k = (r["db"], r["step"])
            out[k][0] += r["n"]
            out[k][1] += r["on_time"]
        return out
    fl_last, fl_prev = flow(done_last), flow(done_prev)

    groups = {}
    for it in items:
        key = (it["source"], it["stage"])
        g = groups.setdefault(key, {"source": it["source"], "kind": it["kind"], "db": it["db"], "stage": it["stage"],
                                    "pending": 0, "overdue": 0, "load": 0.0, "oldest_days": 0, "over_30": 0,
                                    "unassigned": 0, "holders": Counter(), "depts": Counter(), "ages": []})
        g["pending"] += 1
        if it["days_over"] is not None:
            g["overdue"] += 1
            g["load"] += it["days_over"]
            g["oldest_days"] = max(g["oldest_days"], int(it["days_over"]))
            g["over_30"] += it["days_over"] > 30
        if it["created"]:
            g["ages"].append((snap["as_of"] - it["created"]).days)
        if not it["doers"]:
            g["unassigned"] += 1
        for c in it["doers"]:
            g["holders"][c] += 1
            d = (info.get(c) or {}).get("department")
            if d:
                g["depts"][d] += 1
    steps = fms_steps()
    ranked = sorted(groups.values(), key=lambda g: (-g["load"], -g["pending"]))
    out_rows = []
    for i, g in enumerate(ranked, 1):
        step_def = steps.get((g["db"], g["stage"].upper())) if g["kind"] == "FMS" else None
        if g["kind"] == "FMS" and done_last is not None and g["db"] in _tu.get("cols", {}):
            dl = fl_last.get((g["db"], g["stage"].upper()), [0, 0])
            dp = fl_prev.get((g["db"], g["stage"].upper()), [0, 0])
            g["done_last"], g["done_prev"] = dl[0], dp[0]
            g["on_time_pct_last"] = _pct(dl[1], dl[0])
            g["days_to_clear"] = round(g["pending"] / (dl[0] / days)) if dl[0] else None
        row = {"rank": i, "source": g["source"], "step": g["stage"] or "-",
               **({"step_title": step_def["title"]} if step_def and step_def.get("title") else {}),
               "pending": g["pending"], "overdue": g["overdue"],
               "avg_days_overdue": round(g["load"] / g["overdue"], 1) if g["overdue"] else 0,
               "oldest_days_overdue": g["oldest_days"], "delay_load_days": round(g["load"]),
               **({"avg_age_days": round(sum(g["ages"]) / len(g["ages"]))} if g["ages"] else {}),
               "held_by": [{"name": _name(info, c), "department": (info.get(c) or {}).get("department") or None,
                            "count": k, "share_pct": round(100 * k / g["pending"])}
                           for c, k in g["holders"].most_common(3)],
               "departments": [d for d, _ in g["depts"].most_common(3)]}
        if "done_last" in g:
            row.update({f"completed_last_{days}d": g["done_last"], f"completed_prev_{days}d": g["done_prev"],
                        "on_time_pct_last": g["on_time_pct_last"],
                        "days_to_clear_at_current_pace": g["days_to_clear"]})
        if i <= top:
            row["how_to_clear"] = _hints(g, days, step_def, info)
        out_rows.append(row)

    by_kind = defaultdict(lambda: [0, 0])
    by_dept = defaultdict(lambda: [0, 0, 0.0])
    by_person = defaultdict(lambda: [0, 0, 0.0])
    newly_last = newly_prev = 0
    now = snap["as_of"]
    for it in items:
        k = by_kind[it["kind"]]
        k[0] += 1
        k[1] += it["days_over"] is not None
        for c in it["doers"]:
            d = (info.get(c) or {}).get("department") or "(no department)"
            for acc in (by_dept[d], by_person[c]):
                acc[0] += 1
                acc[1] += it["days_over"] is not None
                acc[2] += it["days_over"] or 0
        if it["deadline"] and it["days_over"] is not None:
            age = (now - it["deadline"]).days
            newly_last += age < days
            newly_prev += days <= age < 2 * days
    result = {
        "as_of": now.strftime("%d %b %Y %H:%M"), "scope": label, "period_days": days,
        "totals": {"pending": len(items), "overdue": sum(1 for it in items if it["days_over"] is not None),
                   "by_source": [{"source": s, "pending": v[0], "overdue": v[1]}
                                 for s, v in sorted(by_kind.items(), key=lambda kv: -kv[1][0])]},
        "top_bottlenecks": out_rows[:top],
        "steps_not_listed": max(0, len(out_rows) - top),
        "by_department": [{"department": d, "pending": v[0], "overdue": v[1], "delay_load_days": round(v[2])}
                          for d, v in sorted(by_dept.items(), key=lambda kv: -kv[1][2])[:10]],
        "top_holders": [{"name": _name(info, c), "department": (info.get(c) or {}).get("department") or None,
                         "pending": v[0], "overdue": v[1], "delay_load_days": round(v[2])}
                        for c, v in sorted(by_person.items(), key=lambda kv: -kv[1][2])[:10]],
        "trend": {f"became_overdue_last_{days}d_still_open": newly_last,
                  f"became_overdue_prev_{days}d_still_open": newly_prev,
                  **({f"fms_steps_completed_last_{days}d": sum(v[0] for v in fl_last.values()),
                      f"fms_steps_completed_prev_{days}d": sum(v[0] for v in fl_prev.values())}
                     if done_last is not None else {})},
        "money_at_stake": _money(scope) if not (under or department or source) else
        {"note": "Money figures are given only for the unfiltered whole-company view."},
        "definitions": [
            "Pending = the Master Pending & Complete dashboard's sources (every FMS, Support Ticket, Checklist, "
            "ERP Bill / Billing Data, Gate In/Out, RFI) plus open Delegations; inactive doers and deadlines "
            "before 1 Apr 2026 left out, as on the portal.",
            "Delay load = sum of days overdue of a step's open items (= overdue count x average days overdue); "
            "steps are ranked by it.",
            "Completed / on time = FMS Engine step submissions (task_updates) with the EM Report's doer rules; "
            "on time = done by the step's planned time. Legacy FMS and non-FMS sources have no step trend.",
            "A pool step lists every pool member as a holder, so shares can add up to more than 100%."],
        **({"sources_failed": snap["failed"] + done_failed} if snap["failed"] or done_failed else {})}
    if state is not None:
        state["last_table"] = {"title": "Bottlenecks", "columns": [
            "Rank", "Source", "Step", "Step title", "Pending", "Overdue", "Avg days overdue", "Oldest days overdue",
            "Delay load (days)", "Main holder", "Holder share %"],
            "rows": [[r["rank"], r["source"], r["step"], r.get("step_title", ""), r["pending"], r["overdue"],
                      r["avg_days_overdue"], r["oldest_days_overdue"], r["delay_load_days"],
                      (r["held_by"][0]["name"] if r["held_by"] else ""),
                      (r["held_by"][0]["share_pct"] if r["held_by"] else "")] for r in out_rows]}
    return result


# ── 2. team scorecard ───────────────────────────────────────────────────────
_PLAN_D = ("CAST(GREATEST(COALESCE(d.first_complete_date,'1000-01-01 00:00:00'),"
           "COALESCE(d.second_complete_date,'1000-01-01 00:00:00'),"
           "COALESCE(d.third_complete_date,'1000-01-01 00:00:00')) AS DATETIME)")
_PLAN_S = ("CAST(CASE WHEN s.extension_count > 0 AND s.new_complete_date IS NOT NULL "
           "THEN s.new_complete_date ELSE s.complete_date END AS DATETIME)")


def _agg_sql(kind, lo, hi, lst):
    """GROUP BY person: total due in [lo, hi], done, late (tasks.py rules)."""
    if kind == "checklist":
        f = f"AND UPPER(TRIM(c.EMP_ID)) IN ({lst})" if lst else ""
        return ("SELECT UPPER(TRIM(c.EMP_ID)) AS emp, COUNT(*) AS total, "
                "SUM(TRIM(COALESCE(c.Action,'')) IN ('On Time','Delayed')) AS done, "
                "SUM(TRIM(COALESCE(c.Action,'')) = 'Delayed') AS late FROM alcove_checklist.checklist_data c "
                f"WHERE c.dates >= {lo} AND c.dates <= {hi} {f} GROUP BY emp"), "alcove_checklist"
    if kind == "delegation":
        f = f"WHERE emp_code IN ({lst})" if lst else ""
        return ("SELECT UPPER(TRIM(d.emp_code)) AS emp, COUNT(*) AS total, SUM(d.status = 'Complete') AS done, "
                "SUM(d.status = 'Complete' AND (d.second_complete_date IS NOT NULL "
                "OR d.final_complete_date > d.first_complete_date)) AS late "
                "FROM alcovedb_2024.delegation_tasks d JOIN (SELECT MAX(id) AS mid FROM alcovedb_2024.delegation_tasks "
                f"{f} GROUP BY task_id) L ON L.mid = d.id WHERE d.status <> 'Cancel' "
                f"AND {_PLAN_D} >= {lo} AND {_PLAN_D} <= {hi} GROUP BY emp"), "alcovedb_2024"
    f = f"AND s.solver_emp_code IN ({lst})" if lst else ""
    return ("SELECT UPPER(TRIM(s.solver_emp_code)) AS emp, COUNT(*) AS total, SUM(s.status = 'Complete') AS done, "
            f"SUM(s.status = 'Complete' AND COALESCE(s.actual_time, s.action_time) > {_PLAN_S}) AS late "
            "FROM alcovedb_2024.support_tickets s WHERE s.status IS NOT NULL AND s.status <> 'Cancel' "
            f"AND {_PLAN_S} >= {lo} AND {_PLAN_S} <= {hi} {f} GROUP BY emp"), "alcovedb_2024"


def _resolve_scorecard_people(scope, who, under, department):
    if under:
        codes, head = team_under(scope, under)
        return codes, f"team under {head}"
    if department:
        return _department_codes(scope, department), f"department like '{_safe_text(department, 40)}'"
    w = str(who or "").strip().lower()
    if w in ("company", "everyone", "all", "whole company", "organization", "organisation"):
        if not scope.all_access:
            raise tasks.ScopeError("The whole-company ranking needs full access; I can rank your own team.")
        return None, "whole company"
    if not w:
        if scope.all_access:
            raise tasks.ScopeError("Name a head (under), a department, or who='company' for everyone.")
        return sorted(scope.codes), "your team"
    return tasks.resolve_people(scope, who), "selected people"


def scorecard(scope, who="", under="", department="", period="last_30_days", date_from=None, date_to=None,
              state=None):
    codes, label = _resolve_scorecard_people(scope, who, under, department)
    if codes is not None and len(codes) > 800:
        raise tasks.ScopeError("Too many people for one scorecard: name a head or a department.")
    a, b, plabel = window(period, date_from, date_to, default="last_30_days", max_days=184)
    a = max(a, tasks.EM_START)
    t_now = tasks.now().replace(tzinfo=None)
    lo = _sql_dt(a)
    hi = f"'{min(datetime.combine(b, datetime.max.time()), t_now):%Y-%m-%d %H:%M:%S}'"
    per = defaultdict(lambda: defaultdict(int))
    errors = []
    parts = _chunks(codes) if codes is not None else [None]
    for kind in ("checklist", "delegation", "ticket"):
        for part in parts:
            sql, db = _agg_sql(kind, lo, hi, tasks._in_list(part) if part else "")
            try:
                for r in tasks._q(sql, database=db, limit=5000):
                    p = per[str(r.get("emp") or "").strip().upper()]
                    p[f"{kind}_due"] += _int(r.get("total"))
                    p[f"{kind}_done"] += _int(r.get("done"))
                    p[f"{kind}_late"] += _int(r.get("late"))
            except tasks.mcp_client.NotConnected:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{kind}: {str(exc)[:120]}")
    try:
        done, failed = fms_completions(a, min(b, t_now.date()))
        errors += failed
        for r in done:
            p = per[r["doer"]]
            p["fms_done"] += r["n"]
            p["fms_late"] += r["n"] - r["on_time"]
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001
        errors.append(f"FMS completions: {str(exc)[:120]}")
    snap = snapshot()
    errors += snap["failed"]
    open_now = defaultdict(list)
    for it in snap["items"]:
        for c in it["doers"]:
            open_now[c].append(it)
            if it["kind"] == "FMS" and it["deadline"] and a <= it["deadline"].date() <= b and it["days_over"] is not None:
                per[c]["fms_missed_open"] += 1
    want = set(codes) if codes is not None else {c for c in per if _CODE.match(c)}
    if not scope.all_access:
        want &= scope.codes
    info = people(want)
    want = {c for c in want if (info.get(c) or {}).get("active", True)}
    steps = fms_steps()
    rows = []
    for c in want:
        p = per.get(c, {})
        due = sum(p.get(f"{k}_due", 0) for k in ("checklist", "delegation", "ticket")) + p.get("fms_done", 0) \
            + p.get("fms_missed_open", 0)
        dn = sum(p.get(f"{k}_done", 0) for k in ("checklist", "delegation", "ticket")) + p.get("fms_done", 0)
        late = sum(p.get(f"{k}_late", 0) for k in ("checklist", "delegation", "ticket", "fms"))
        opens = open_now.get(c, [])
        overdue = [it for it in opens if it["days_over"] is not None]
        oldest = max(overdue, key=lambda it: it["days_over"], default=None)
        loss = {
            "Checklist not done": p.get("checklist_due", 0) - p.get("checklist_done", 0),
            "Checklist done late": p.get("checklist_late", 0),
            "Delegations not done": p.get("delegation_due", 0) - p.get("delegation_done", 0),
            "Delegations late / revised": p.get("delegation_late", 0),
            "Tickets not solved": p.get("ticket_due", 0) - p.get("ticket_done", 0),
            "Tickets solved late": p.get("ticket_late", 0),
            "FMS steps done late": p.get("fms_late", 0),
            "FMS steps past deadline, still open": p.get("fms_missed_open", 0)}
        src_over = Counter((it["source"] + (f" {it['stage']}" if it["stage"] else "")) for it in overdue)
        rows.append({
            "code": c, "name": _name(info, c), "department": (info.get(c) or {}).get("department") or None,
            "due": due, "done": dn, "on_time": dn - late, "late": late, "not_done": due - dn,
            "on_time_pct": _pct(dn - late, due), "done_pct": _pct(dn, due),
            "pending_now": len(opens), "overdue_now": len(overdue),
            "oldest_overdue": ({"days": int(oldest["days_over"]), "source": oldest["source"],
                                "step": (steps.get((oldest["db"], oldest["stage"].upper())) or {}).get("title")
                                or oldest["stage"] or None, "task": oldest["task"][:80]} if oldest else None),
            "_loss": loss, "_src_over": src_over,
            "breakdown": {k: p.get(k, 0) for k in ("checklist_due", "checklist_done", "checklist_late",
                                                   "delegation_due", "delegation_done", "delegation_late",
                                                   "ticket_due", "ticket_done", "ticket_late", "fms_done",
                                                   "fms_late", "fms_missed_open")}})
    ranked = sorted([r for r in rows if r["due"] >= MIN_DUE_TO_RANK],
                    key=lambda r: (-(r["on_time_pct"] or 0), r["overdue_now"], -r["due"]))
    unranked = sorted([r for r in rows if r["due"] < MIN_DUE_TO_RANK], key=lambda r: r["name"])
    for i, r in enumerate(ranked, 1):
        r["rank"] = i

    def why_top(r):
        bits = [f"{r['on_time']} of {r['due']} due items done on time ({r['on_time_pct']}%)"]
        bits.append("nothing overdue now" if not r["overdue_now"] else f"{r['overdue_now']} overdue now")
        b_ = r["breakdown"]
        vol = {"Checklist": b_["checklist_due"], "Delegations": b_["delegation_due"], "Tickets": b_["ticket_due"],
               "FMS steps": b_["fms_done"] + b_["fms_missed_open"]}
        big = max(vol, key=vol.get)
        bits.append(f"largest share of work: {big} ({vol[big]})")
        return bits

    def why_support(r):
        bits = [f"{r['on_time']} of {r['due']} due items on time ({r['on_time_pct']}%)"]
        for k, v in sorted(r["_loss"].items(), key=lambda kv: -kv[1])[:2]:
            if v > 0:
                bits.append(f"{k}: {v}")
        if r["overdue_now"]:
            where = ", ".join(f"{s} ({n})" for s, n in r["_src_over"].most_common(2))
            o = r["oldest_overdue"]
            bits.append(f"{r['overdue_now']} overdue now, mostly {where}; oldest {o['days']} days"
                        + (f" ({o['source']}: {o['task']})" if o else ""))
        return bits

    def view(r, reasons=None):
        out = {k: v for k, v in r.items() if not k.startswith("_") and k not in ("code", "breakdown")}
        if reasons:
            out["why"] = reasons
        return out
    top = [view(r, why_top(r)) for r in ranked[:3]]
    support = [view(r, why_support(r)) for r in (ranked[-3:][::-1] if len(ranked) > 3 else [])]
    if state is not None:
        state["last_table"] = {"title": f"Team scorecard {plabel}", "columns": [
            "Rank", "Name", "Department", "Due", "Done", "On time", "Late", "Not done", "On time %",
            "Pending now", "Overdue now", "Oldest overdue (days)", "Checklist due", "Checklist done",
            "Delegations due", "Delegations done", "Tickets due", "Tickets done", "FMS steps done",
            "FMS steps late", "FMS past deadline open"],
            "rows": [[r.get("rank", ""), r["name"], r["department"] or "", r["due"], r["done"], r["on_time"],
                      r["late"], r["not_done"], r["on_time_pct"] if r["on_time_pct"] is not None else "",
                      r["pending_now"], r["overdue_now"], (r["oldest_overdue"] or {}).get("days", ""),
                      r["breakdown"]["checklist_due"], r["breakdown"]["checklist_done"],
                      r["breakdown"]["delegation_due"], r["breakdown"]["delegation_done"],
                      r["breakdown"]["ticket_due"], r["breakdown"]["ticket_done"], r["breakdown"]["fms_done"],
                      r["breakdown"]["fms_late"], r["breakdown"]["fms_missed_open"]] for r in ranked + unranked]}
    return {
        "period": plabel, "who": label, "as_of": t_now.strftime("%d %b %Y %H:%M"),
        "people": len(rows), "ranked": len(ranked),
        "top_3": top, "needs_support_3": support,
        "ranking": [view(r) for r in ranked[:40]],
        "ranking_not_listed": max(0, len(ranked) - 40),
        "not_ranked_too_few_items": [r["name"] for r in unranked][:40],
        "definitions": [
            "Due = Checklist, Delegation and Support Ticket items whose deadline fell in the period (tasks.py / EM "
            "Report rules), plus FMS Engine steps completed in the period and FMS steps whose deadline fell in the "
            "period and are still open.",
            "On time % = items done by their deadline / items due. Ranked by on time %, then fewer overdue now; "
            f"people with fewer than {MIN_DUE_TO_RANK} items due are not ranked.",
            "Pending / overdue now = every Master Pending dashboard source plus open delegations.",
            "This is the bot's measure, not the official EM score (which also counts MOM, PMS, Group D and uses "
            "the deadline before PC follow-ups)."],
        "tip": "export_excel with use_last_table=true sends the full table.",
        **({"sources_failed": errors} if errors else {})}


# ── 3. flexible counts ──────────────────────────────────────────────────────
ALIASES = {
    "labour": ["new_labour_creation_fms"], "labor": ["new_labour_creation_fms"],
    "material": ["new_material_creation_fms", "new_material_creation_triveni_fms"],
    "wo": ["fms_amendment_requisition_all_project", "fms_amendment_requisition_new_kolkata"],
    "work order": ["fms_amendment_requisition_all_project", "fms_amendment_requisition_new_kolkata"],
    "work orders": ["fms_amendment_requisition_all_project", "fms_amendment_requisition_new_kolkata"],
    "po": ["fms_purchase_26"], "purchase": ["fms_purchase_26"], "purchase order": ["fms_purchase_26"],
    "purchase orders": ["fms_purchase_26"], "pos": ["fms_purchase_26"], "wos": ["fms_amendment_requisition_all_project",
                                                                              "fms_amendment_requisition_new_kolkata"],
    "requisition": ["fms_amendment_requisition_all_project", "fms_amendment_requisition_new_kolkata",
                    "requisition_issue"],
    "store requisition": ["requisition_issue"], "issue": ["requisition_issue"],
    "vendor": ["fms_new_vendor_registration_2026"], "contractor": ["fms_new_contractor_registration_2026"],
    "boq": ["fms_boq_estimation_26"], "estimation": ["fms_boq_estimation_26"],
    "petty cash": ["fms_petty_cash_2026", "fms_triveni_cam_petty_cash"],
    "budget": ["fms_budget_new"], "task creation": ["new_task_creation_fms"],
}
VIRTUAL_SOURCES = ("delegation", "ticket")
GROUPS = ("library", "project", "stage", "status", "raised_by", "doer", "month", "fms", "budget_head")
_RAISER_COLS = ("created_emp_code", "created_emp_id", "raiser_emp_code")
_DOER_COLS = ("actual_emp_code", "actual_emp_id", "emp_code", "employee_code", "allocate_emp_code", "allocate_emp_id")
_tcols = {}


def _tasks_cols(db):
    """Columns of <db>.tasks (describe_table / INFORMATION_SCHEMA), cached 6 h."""
    hit = _tcols.get(db)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    cols = set()
    try:
        disc = _pc()._disc
        if disc.get("cols") and db in disc["cols"]:
            cols = set(disc["cols"][db])
    except Exception:  # noqa: BLE001
        cols = set()
    if not cols:
        try:
            d = tasks.mcp_client.call_tool("describe_table", {"database": db, "table": "tasks"}) or {}
            cols = {c.get("name") for c in d.get("columns", [])}
        except tasks.mcp_client.NotConnected:
            raise
        except Exception:  # noqa: BLE001
            cols = set()
        if not cols:
            import db_direct
            if db_direct.configured():
                try:
                    cols = {r["c"] for r in db_direct.query(
                        "SELECT COLUMN_NAME AS c FROM INFORMATION_SCHEMA.COLUMNS "
                        f"WHERE TABLE_SCHEMA = '{db}' AND TABLE_NAME = 'tasks'", limit=500)}
                except db_direct.DirectDBError:
                    cols = set()
    _tcols[db] = (time.time(), cols)
    return cols


def resolve_sources(fms):
    """[(db or virtual name, title)] for the asker's words: aliases, engine FMS
    titles / keys / schemas, 'delegation', 'ticket', or a legacy schema name."""
    raw = fms if isinstance(fms, list) else re.split(r",|;|\bor\b|\band\b|/", str(fms or ""))
    terms = [re.sub(r"\s+", " ", str(t).strip().lower()) for t in raw if str(t).strip()]
    if not terms:
        raise tasks.ScopeError("Which FMS or source? e.g. 'labour creation', 'WO requisition', 'purchase', "
                               "'delegation', 'ticket'.")
    defs = fms_defs()
    pc = _pc()
    out = []
    for term in terms:
        t = re.sub(r"\b(fms|creations?|raised|steps?|release[sd]?|new|pending|any|the|of|to|related|all|"
                   r"requests?)\b", " ", term)
        t = re.sub(r"\s+", " ", t).strip() or term
        if "deleg" in term:
            out.append(("delegation", "Delegation"))
            continue
        if "ticket" in term:
            out.append(("ticket", "Support Ticket"))
            continue
        dbs = ALIASES.get(t) or ALIASES.get(term)
        if not dbs:
            keys = [k for k in ALIASES if re.search(rf"\b{re.escape(k)}\b", t)]
            if len(keys) > 1:          # 'wo requisition' = the WO FMS, not every requisition
                keys = [k for k in keys if k not in ("requisition", "issue")] or keys
            dbs = [db for k in keys for db in ALIASES[k]]
        if not dbs:
            hits = [d for d in defs if term in d["title"].lower() or t in d["title"].lower()
                    or t.replace(" ", "_") in d["fms_key"].lower() or t.replace(" ", "_") in d["task_db"].lower()]
            dbs = [d["task_db"] for d in hits]
        if not dbs and _IDENT.match(term) and pc._db_ok(term) and _tasks_cols(term):
            dbs = [term]
        if not dbs:
            raise tasks.ScopeError(f"No FMS matches '{term}'. Some names: " +
                                   "; ".join(d["title"] for d in defs[:12]) + "; or 'delegation', 'ticket'.")
        for db in dbs:
            if pc._db_ok(db) or db in ("new_labour_creation_fms", "new_material_creation_fms"):
                out.append((db, _title_of(db)))
    seen, uniq = set(), []
    for db, title in out:
        if db not in seen:
            seen.add(db)
            uniq.append((db, title))
    if len(uniq) > 12:
        raise tasks.ScopeError("That matches too many FMS; please be more specific.")
    return uniq


def _target(db):
    """Expressions for one countable source (alias t)."""
    if db == "delegation":
        plan = _PLAN_D.replace("d.", "t.")
        return {"from": "alcovedb_2024.delegation_tasks t JOIN (SELECT task_id AS tid, MAX(id) AS mid, "
                        "MIN(created_at) AS raised FROM alcovedb_2024.delegation_tasks GROUP BY task_id) L "
                        "ON L.mid = t.id",
                "database": "alcovedb_2024", "id": "t.task_id", "name": "t.task_name", "created": "L.raised",
                "raiser": "t.created_by", "doer": "t.emp_code", "stage": "''", "status": "t.status",
                "project": None, "library": None, "budget_head": None, "deadline": plan, "base": "1=1",
                "pending": "t.status NOT IN ('Complete','Cancel')", "completed": "t.status = 'Complete'",
                "cancelled": "t.status = 'Cancel'", "department": "t.department"}
    if db == "ticket":
        return {"from": "alcovedb_2024.support_tickets t", "database": "alcovedb_2024", "id": "t.id",
                "name": "t.task_name", "created": "t.submitted_date", "raiser": "t.raiser_emp_code",
                "doer": "t.solver_emp_code", "stage": "t.status", "status": "t.status", "project": None,
                "library": None, "budget_head": None,
                "deadline": "COALESCE(t.new_complete_date, t.complete_date)", "base": "t.status IS NOT NULL",
                "pending": "t.status IN ('Pending','Revision','Re-Open')",              # APP.py:31625
                "completed": "t.status = 'Complete'", "cancelled": "t.status = 'Cancel'", "department": None}
    cols = _tasks_cols(db)
    if not cols or "task_id" not in cols or "status" not in cols:
        raise tasks.ScopeError(f"{_title_of(db)}: its task table could not be read.")
    pc = _pc()
    col = lambda c: f"t.`{c}`" if c in cols else None  # noqa: E731
    pick = lambda cands: next((f"t.`{c}`" for c in cands if c in cols), None)  # noqa: E731
    lib = next((c for c in sorted(cols) if "library" in c.lower()), None)
    bh = {"new_task_creation_fms": "budget_head", "fms_boq_estimation_26": "final_budget_head",
          "new_labour_creation_fms": "location", "new_material_creation_fms": "location",
          "new_material_creation_triveni_fms": "location",
          "labour_material_modification_merge_db1": "location"}.get(db)        # APP.py:34015
    stage_ok = ("COALESCE(t.`current_stage`,'') NOT IN ('Completed','Estimation') AND "
                "UPPER(TRIM(COALESCE(t.`current_stage`,''))) <> 'STOP'") if "current_stage" in cols else "1=1"
    pend = pc.PC_PENDING_WHERE.get(db, "LOWER(`status`) = 'pending'").replace("`status`", "t.`status`")
    if db not in pc.PC_PENDING_WHERE:
        pend = f"{pend} AND {stage_ok}"
    raw_label = pc._label_expr(db, cols)
    label = re.sub(r"`(task_details|task_name|task)`", r"t.`\1`", raw_label)
    return {"from": f"`{db}`.`tasks` t", "database": db, "id": "t.`task_id`", "name": label,
            "created": col("created_at"), "raiser": pick(_RAISER_COLS), "doer": pick(_DOER_COLS),
            "stage": col("current_stage") or "''", "status": "t.`status`", "project": col("project"),
            "library": f"t.`{lib}`" if lib else None, "budget_head": col(bh) if bh else col("budget_head"),
            "deadline": col("planned_end_time"), "base": "t.`is_view` = 1" if "is_view" in cols else "1=1",
            "pending": pend, "completed": "LOWER(t.`status`) IN ('completed','done')",
            "cancelled": "LOWER(t.`status`) IN ('cancelled','canceled','cancel','rejected')", "department": None}


STATUSES = ("all", "pending", "overdue", "completed", "cancelled")


def counts(scope, fms, raised_by="", period="", date_from=None, date_to=None, status="all", group_by="",
           project="", stage="", details=False, limit=50, state=None):
    status = (status or "all").lower()
    if status not in STATUSES:
        raise tasks.ScopeError("status must be one of: " + ", ".join(STATUSES) + ".")
    group_by = (group_by or "").lower().replace(" ", "_")
    if group_by and group_by not in GROUPS + ("department",):
        raise tasks.ScopeError("group_by must be one of: " + ", ".join(GROUPS + ("department",)) + ".")
    if period:
        a, b, plabel = window(period, date_from, date_to, default="last_30_days", max_days=400)
    elif status in ("pending", "overdue"):
        a, b, plabel = None, None, "all open items (any raise date)"
    else:
        a, b, plabel = window("last_30_days")
    raisers, fuzzy_notes = None, []
    if raised_by:
        raisers = set()
        for part in re.split(r",|;|\bor\b|\band\b", str(raised_by)):
            if part.strip():
                found, close = resolve_fuzzy(scope, part.strip())
                raisers |= set(found)
                if close:
                    fuzzy_notes.append(f"'{part.strip()}' read as '{close}' (closest name on the roster).")
    limit = max(1, min(int(limit or 50), 100))
    t_now = tasks.now().replace(tzinfo=None)
    now_lit = f"'{t_now:%Y-%m-%d %H:%M:%S}'"
    proj = _safe_text(project, 60)
    stage_code = str(stage or "").strip().upper()
    if stage_code and not _STEP.match(stage_code):
        raise tasks.ScopeError("stage must be a step code like P2.")
    steps = fms_steps()
    totals = Counter()
    groups = defaultdict(Counter)
    detail_rows, notes, errors, per_source = [], [], [], []
    for db, title in resolve_sources(fms):
        try:
            tg = _target(db)
        except tasks.ScopeError as exc:
            errors.append(str(exc))
            continue
        conds = [tg["base"]]
        if a is not None:
            if not tg["created"]:
                notes.append(f"{title}: no raise date recorded, so the period is not applied.")
            else:
                conds.append(f"{tg['created']} >= {_sql_dt(a)} AND {tg['created']} <= {_sql_dt(b, True)}")
        if status == "pending":
            conds.append(f"({tg['pending']})")
        elif status == "overdue":
            if not tg["deadline"]:
                errors.append(f"{title}: no deadline column, overdue not known.")
                continue
            conds.append(f"({tg['pending']}) AND {tg['deadline']} < {now_lit}")
        elif status in ("completed", "cancelled"):
            conds.append(f"({tg[status]})")
        if raisers is not None:
            if not tg["raiser"]:
                errors.append(f"{title}: the raiser is not recorded.")
                continue
            conds.append(f"UPPER(TRIM({tg['raiser']})) {_COLL} IN ({tasks._in_list(sorted(raisers))})")
        if not scope.all_access:
            who = [f"UPPER(TRIM({tg[k]})) {_COLL} IN ({tasks._in_list(sorted(scope.codes))})"
                   for k in ("raiser", "doer") if tg[k]]
            if not who:
                continue
            conds.append("(" + " OR ".join(who) + ")")
        if proj:
            if not tg["project"]:
                errors.append(f"{title}: no project column.")
                continue
            conds.append(f"{tg['project']} LIKE '%{proj}%'")
        if stage_code:
            conds.append(f"UPPER(TRIM({tg['stage']})) = '{stage_code}'")
        gexpr = {"library": tg["library"], "project": tg["project"], "stage": f"UPPER(TRIM({tg['stage']}))",
                 "status": tg["status"], "raised_by": f"UPPER(TRIM({tg['raiser']}))" if tg["raiser"] else None,
                 "doer": f"UPPER(TRIM({tg['doer']}))" if tg["doer"] else None,
                 "department": tg["department"],
                 "month": f"DATE_FORMAT({tg['created']}, '%Y-%m')" if tg["created"] else None,
                 "budget_head": tg["budget_head"], "fms": "''", "": "''"}.get(group_by)
        if group_by and group_by not in ("fms", "department") and gexpr is None:
            notes.append(f"{title}: has no '{group_by}' field; counted under '(not recorded)'.")
        if group_by == "department" and gexpr is None:
            gexpr = f"UPPER(TRIM({tg['doer']}))" if tg["doer"] else None
        gexpr = gexpr or "''"
        bucket = (f"CASE WHEN {tg['completed']} THEN 'Completed' WHEN {tg['cancelled']} THEN 'Cancelled' "
                  f"WHEN {tg['pending']} THEN 'Pending' ELSE 'Other' END")
        over = (f"SUM(CASE WHEN ({tg['pending']}) AND {tg['deadline']} < {now_lit} THEN 1 ELSE 0 END)"
                if tg["deadline"] else "0")
        where = " AND ".join(conds)
        try:
            rows = tasks._q(f"SELECT {_t(gexpr)} AS g, {bucket} AS st, COUNT(*) AS n, {over} AS overdue "
                            f"FROM {tg['from']} WHERE {where} GROUP BY g, st", database=tg["database"], limit=3000)
        except tasks.mcp_client.NotConnected:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{title}: {str(exc)[:140]}")
            continue
        src_tot = Counter()
        for r in rows:
            n, st = _int(r.get("n")), r.get("st") or "Other"
            g = str(r.get("g") or "").strip() or "(not recorded)"
            if group_by == "fms":
                g = title
            src_tot[st] += n
            src_tot["overdue"] += _int(r.get("overdue"))
            if group_by:
                groups[g][st] += n
                groups[g]["overdue"] += _int(r.get("overdue"))
        totals.update(src_tot)
        per_source.append({"source": title, "total": sum(v for k, v in src_tot.items() if k != "overdue"),
                           **{k: v for k, v in src_tot.items() if v}})
        if details:
            dl = f"DATE_FORMAT({tg['deadline']}, '%Y-%m-%d %H:%i')" if tg["deadline"] else "NULL"
            cr = f"DATE_FORMAT({tg['created']}, '%Y-%m-%d %H:%i')" if tg["created"] else "NULL"
            extra = ", ".join(f"{_t(tg[k])} AS {k}" if tg[k] else f"NULL AS {k}"
                              for k in ("project", "library", "raiser", "doer"))
            order = tg["created"] or tg["id"]
            try:
                for r in tasks._q(f"SELECT {tg['id']} AS task_id, {_t(tg['name'])} AS task, "
                                  f"{_t(tg['stage'])} AS stage, {tg['status']} AS status, {extra}, "
                                  f"{cr} AS raised_on, {dl} AS deadline FROM {tg['from']} WHERE {where} "
                                  f"ORDER BY {order} DESC LIMIT {limit}", database=tg["database"], limit=limit):
                    r["source"], r["db"] = title, db
                    detail_rows.append(r)
            except tasks.mcp_client.NotConnected:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{title} details: {str(exc)[:140]}")
    codes = set(raisers or ())
    if group_by in ("raised_by", "doer", "department"):
        codes |= {g for g in groups if _CODE.match(g)}
    for r in detail_rows:
        codes |= {str(r.get(k) or "").strip().upper() for k in ("raiser", "doer")}
    info = people(codes)
    if group_by == "department":
        merged = defaultdict(Counter)
        for g, c in groups.items():
            merged[(info.get(g) or {}).get("department") or g].update(c)
        groups = merged
    elif group_by in ("raised_by", "doer"):
        groups = {(f"{_name(info, g)} ({g})" if _CODE.match(g) else g): c for g, c in groups.items()}
    total = sum(v for k, v in totals.items() if k != "overdue")
    group_rows = sorted(({"group": g, "total": sum(v for k, v in c.items() if k != "overdue"),
                          **{k: v for k, v in c.items() if v}} for g, c in groups.items()),
                        key=lambda x: (-x["total"], str(x["group"])))
    details_out = []
    for r in sorted(detail_rows, key=lambda r: str(r.get("raised_on") or ""), reverse=True)[:limit]:
        st = str(r.get("stage") or "").strip()
        details_out.append({k: v for k, v in {
            "source": r["source"], "task_id": r.get("task_id"), "task": str(r.get("task") or "")[:100],
            "step": st or None, "step_title": (steps.get((r["db"], st.upper())) or {}).get("title"),
            "status": r.get("status"), "project": r.get("project"), "library": r.get("library"),
            "raised_by": _name(info, str(r.get("raiser") or "").strip().upper()) if r.get("raiser") else None,
            "doer": _name(info, str(r.get("doer") or "").strip().upper()) if r.get("doer") else None,
            "raised_on": r.get("raised_on"), "deadline": r.get("deadline")}.items() if v not in (None, "")})
    if state is not None:
        if details_out:
            cols = ["Source", "Task ID", "Task", "Step", "Step title", "Status", "Project", "Library", "Raised by",
                    "Doer", "Raised on", "Deadline"]
            keys = ["source", "task_id", "task", "step", "step_title", "status", "project", "library", "raised_by",
                    "doer", "raised_on", "deadline"]
            state["last_table"] = {"title": "Task list", "columns": cols,
                                   "rows": [[d.get(k, "") for k in keys] for d in details_out]}
        elif group_rows:
            sts = sorted({k for g in group_rows for k in g if k not in ("group", "total")})
            state["last_table"] = {"title": f"Counts by {group_by}", "columns": [group_by.title(), "Total"] + sts,
                                   "rows": [[g["group"], g["total"]] + [g.get(s, 0) for s in sts] for g in group_rows]}
    return {
        "period": plabel, "status_filter": status, "as_of": t_now.strftime("%d %b %Y %H:%M"),
        **({"raised_by": [_name(info, c) for c in sorted(raisers)]} if raisers else {}),
        **({"project_like": proj} if proj else {}), **({"stage": stage_code} if stage_code else {}),
        "total": total, "by_status": {k: v for k, v in totals.items() if k != "overdue" and v},
        "overdue_among_pending": totals.get("overdue", 0),
        "by_source": per_source,
        **({"group_by": group_by, "groups": group_rows[:60]} if group_by else {}),
        **({"tasks": details_out, "tasks_not_listed": max(0, total - len(details_out))} if details else {}),
        "notes": fuzzy_notes + notes + ["The period is the raise date (created_at). Pending = the Master Pending dashboard rule "
                          "(status Pending, not stopped / cancelled)."]
        + ([] if scope.all_access else ["Only tasks raised by or assigned to people you may see are counted."]),
        **({"sources_failed": errors} if errors else {})}


# ── plug-in contract ────────────────────────────────────────────────────────
_PERIOD = {"type": "string", "description": "today, yesterday, this_week, last_week, this_month, last_month, "
                                            "last_7_days, last_30_days, last_90_days, last_3_months, "
                                            "last_6_months, this_fy, all, range, or last_N_days."}
TOOLS = [
    {"name": "insight_bottlenecks", "who": "all",
     "description": "Where work is stuck: every pending item (all FMS, support tickets, checklist, ERP bills, "
                    "Gate In/Out, RFI, delegations) grouped by source and step, ranked by delay load (overdue "
                    "count x average days overdue), with who / which departments hold them, completions trend "
                    "vs the previous period, days to clear at the current pace, a how-to-clear hint per step, "
                    "and the money tied up where the data records it (and what cannot be measured). Full "
                    "access: whole company; others: their own team only.",
     "input_schema": {"type": "object", "properties": {
         "under": {"type": "string", "description": "Only the team under this person (name or code)."},
         "department": {"type": "string", "description": "Only doers of this department."},
         "source": {"type": "string", "description": "Only sources / FMS whose name contains this."},
         "days": {"type": "integer", "description": "Trend period in days (7-90, default 30)."},
         "top": {"type": "integer", "description": "How many steps to explain (default 8, max 20)."}},
         "additionalProperties": False}},
    {"name": "insight_team_scorecard", "who": "all",
     "description": "Per-person scorecard over a period: items due, done, on time, late, not done, pending and "
                    "overdue now, oldest overdue item; ranked by on-time %, with the top 3 and the 'needs "
                    "support' 3 and the reasons from the data. who: 'team' (default for HODs), a name / code, "
                    "or 'company' (full access). under: the team under a person (HOD or reporting authority).",
     "input_schema": {"type": "object", "properties": {
         "who": {"type": "string"}, "under": {"type": "string"}, "department": {"type": "string"},
         "period": _PERIOD, "date_from": {"type": "string"}, "date_to": {"type": "string"}},
         "additionalProperties": False}},
    {"name": "insight_counts", "who": "all",
     "description": "Counts of tasks in one or more FMS (e.g. 'labour creation', 'WO requisition', 'purchase', "
                    "'material creation', 'requisition') or 'delegation' / 'ticket': raised in a period (by raise "
                    "date), by status (pending, overdue, completed, cancelled), raised by a person (several: "
                    "'A or B'), for a project or step; group_by library, project, stage, status, raised_by, doer, "
                    "department, month, fms or budget_head; details=true lists the tasks (latest first).",
     "input_schema": {"type": "object", "properties": {
         "fms": {"type": "string", "description": "FMS / source names, comma separated."},
         "raised_by": {"type": "string"}, "period": _PERIOD,
         "date_from": {"type": "string"}, "date_to": {"type": "string"},
         "status": {"type": "string", "enum": list(STATUSES)},
         "group_by": {"type": "string", "enum": list(GROUPS) + ["department"]},
         "project": {"type": "string"}, "stage": {"type": "string", "description": "Step code, e.g. P2."},
         "details": {"type": "boolean"}, "limit": {"type": "integer", "description": "Task lines (max 100)."}},
         "required": ["fms"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "insight_bottlenecks":
        return bottlenecks(scope, args.get("under", ""), args.get("department", ""), args.get("source", ""),
                           args.get("days") or 30, args.get("top") or 8, state)
    if name == "insight_team_scorecard":
        return scorecard(scope, args.get("who", ""), args.get("under", ""), args.get("department", ""),
                         args.get("period") or "last_30_days", args.get("date_from"), args.get("date_to"), state)
    if name == "insight_counts":
        return counts(scope, args.get("fms", ""), args.get("raised_by", ""), args.get("period", ""),
                      args.get("date_from"), args.get("date_to"), args.get("status") or "all",
                      args.get("group_by", ""), args.get("project", ""), args.get("stage", ""),
                      bool(args.get("details")), args.get("limit") or 50, state)
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
