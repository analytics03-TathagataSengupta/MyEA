"""
Project health card (owner, 11-Dec-2026): one page per project for directors
and management - "how is Sangam doing?" - and a comparison table across every
project. Read-only.

PROJECTS
  The project master the portal itself uses: alcovedb_2024.fms_project
  (project_name, aliases JSON, sort; is_view = 1), fms_engine.py:2824-2850
  fms_project_rows / fms_canonical_project ("nothing else is ever written into
  a task's project column"). The owner's list and renames (THE CALYX -> ALCOVE
  CROWN, ALCOVE ORIGYN -> ALCOVE LUXURIA, ...) are in
  sql/fms_engine/41_project_master_2026-11-23.sql; the old names are aliases,
  so rows that still carry them are matched. "Prayag" is not on the master: it
  is a sales-only project (APP.py:52927 SBS_PROJECT_IDS "9 = Prayag").
  The per-project Budget Actual schemas carry stream letters in `project`
  (fms_engine.py:963 project_values) and are mapped by schema
  (APP.py:9760-9783 _ba_groups): SCHEMA_PROJECT below.

SECTIONS (each only if its source exists / answers; a failed source is listed)
  FMS        every schema with a `tasks` table the Master Pending desk scans
             (features.pc_desk._desk_dbs = APP.py:30408 discovery, EXCLUDED_DBS
             APP.py:29638), pending as _pc_fetch_pending_db (APP.py:31476,
             PC_PENDING_WHERE :30893), deadline before 1 Apr 2026 dropped
             (PC_MIN_DEADLINE, APP.py:33088), matched on tasks.project.
             Grouped by FMS and step (step titles: fms_step of the current
             version, features.insights.fms_steps); oldest overdue items.
  Bills      bill_erp_data.task_updates, the Master Pending "ERP Bill" /
             "Billing Data" pending rule (APP.py:31715-31759 = tasks.BILL_PENDING),
             grouped by the desk it is with (to_user_category), t.project.
  RFI        rfi.rfi pending as _pc_fetch_rfi (APP.py:32016): not Approved and
             LINK2 or LINK3 open; r.project; age from check_datetime.
  Gate In/Out  gate_in_out.gate_in_out pending link ladder (APP.py:19017
             GATE_IN_OUT_PENDING_LADDER, _pc_fetch_gate_in_out :31942);
             exception = the pending link's planned time has passed.
  Purchase   fms_purchase_26.tasks (Purchase FMS, erp_purchase_api.py:5-6
             step groups, features.purchase.GROUPS), open = not DONE_STATUSES,
             not STOP, is_view = 1 (features.purchase.purchase_list).
  Scaffolding  requisition_issue.tasks issued - received > 0 (scaffolding_
             stages.py:243-279 stock_rows, features.scaffolding.stock). The
             table has no project column: location_of_use is matched against
             the project's key words (shown as such).
  Support tickets  alcovedb_2024.support_tickets open (Pending / Revision /
             Re-Open, APP.py:31625). Tickets carry NO project (insert APP.py:12586):
             the section counts open tickets whose title names the project and
             says so.

WHO (decided here, reported to the owner)
  * The full-access list (scope.all_access).
  * The portal has no "project head / project director" mapping: session
    'projects' is read (APP.py:20373, 21704) but never set at login, and
    PC_DIRECTORS (access.py) are company directors, not per project. The only
    per-project people lists are the project coordinators of PC_PROJECT_MAP
    (APP.py:18834, used by can_pc_access_project_gate_in_out :18866) and the
    RFI PC map PC_PROJECT_MAP_rfi (APP.py:28478). Those coordinators get the
    card of THEIR projects (both are portal "see all" users already:
    AR001982 is full access, AR000367 is FMS_VIEW_CANCEL_ONLY APP.py:33201).
  * project_health_all: full access only.
"""

import json
import re
import threading
import time
from datetime import date, datetime

import tasks

NAME = "project_health"
PROMPT = ("- Project health (directors / management): project_health for one project ('how is Sangam / Triveni "
          "doing', 'Curve status card') - open FMS tasks by FMS and step, overdue and oldest, bills stuck by desk, "
          "open RFIs, Gate In/Out exceptions, pending purchase, scaffolding out on site, tickets naming the project; "
          "pdf=true sends it as a PDF. project_health_all compares every project in one table.")

CACHE_S = 300
PC_MIN_DEADLINE = date(2026, 4, 1)                       # APP.py PC_MIN_DEADLINE

# APP.py:18834 PC_PROJECT_MAP (project -> its PCs), keys as written there
# ('NNEW KOLKATA - SANGAM' is the portal's own typo; read as Sangam).
PC_PROJECT_MAP = {
    "THE CURVE": ("AR001982", "AR000367"), "NEW KOLKATA - SANGAM": ("AR001982", "AR000367"),
    "NEW KOLKATA - TRIVENI": ("AR001982", "AR000367"),
    "NEW KOLKATA TRIVENI - MALL & MULTIPLEX": ("AR001982", "AR000367"),
    "NEW KOLKATA TRIVENI - CAM": ("AR001982", "AR000367"), "THE CALYX": ("AR001982", "AR000367"),
    "ALCOVE DUETS": ("AR001982", "AR000367"), "ALCOVE ORIGYN": ("AR001982", "AR000367"),
    "ALCOVE NORTH BLOCK": ("AR001982", "AR000367"), "AMBA-HO": ("AR001982", "AR000367"),
    "ACPL - HO": ("AR001982", "AR000367"), "ALL LOT - SUNDARVAN": ("AR001982", "AR000367"),
    "ADLLP - MAINTENANCE SANGAM": ("AR001982", "AR000367"), "ADLLP - Mall Road": ("AR001982", "AR000367"),
    "ALCOVE ESTATE": ("AR001982", "AR000367"),
}
# APP.py:28478 PC_PROJECT_MAP_rfi (PC -> projects): every project for both.
PC_PROJECT_MAP_RFI = {"AR000367": "*", "AR000623": "*"}
COORDINATORS = {c for v in PC_PROJECT_MAP.values() for c in v} | set(PC_PROJECT_MAP_RFI)

# Per-project schemas whose `project` column holds stream letters (APP.py:9760-9783).
SCHEMA_PROJECT = {
    "fms_ba_sangam": "NEW KOLKATA - SANGAM", "fms_ba_triveni": "NEW KOLKATA - TRIVENI",
    "fms_ba_triveni_mall": "NEW KOLKATA TRIVENI - MALL & MULTIPLEX", "fms_ba_duets": "ALCOVE DUETS",
    "fms_ba_curve": "THE CURVE", "fms_overhead_details_sangam": "NEW KOLKATA - SANGAM",
    "fms_triveni_cam_petty_cash": "NEW KOLKATA TRIVENI - CAM",
}

# When fms_project cannot be read: the master as of 41_project_master_2026-11-23.sql.
FALLBACK_PROJECTS = [
    ("NEW KOLKATA - SANGAM", ["Project Sangam", "New kolkata - Sangam", "IT NEW KOLKATA - SANGAM", "Sangam",
                              "NNEW KOLKATA - SANGAM"]),
    ("NEW KOLKATA - TRIVENI", ["Triveni"]),
    ("NEW KOLKATA TRIVENI - MALL & MULTIPLEX", ["NEW KOLKATA TRIVENI - MALL", "New Kolkata Triveni Mall",
                                                "NEW KOLKATA - TRIVENI MALL"]),
    ("NEW KOLKATA TRIVENI - CAM", ["New Kolkata - Triveni CAM"]),
    ("THE CURVE", ["IT THE CURVE", "The Curve", "Curve"]),
    ("ALCOVE CROWN", ["THE CALYX", "Alcove Calyx", "ALCOVE CALYX"]),
    ("ALCOVE DUETS", ["IT ALCOVE DUETS", "Alcove Duets", "Duet"]),
    ("ALCOVE LUXURIA", ["ALCOVE ORIGYN", "Alcove Origin", "IT ALCOVE ORIGYN", "IT ALCOVE LUXURIA"]),
    ("ALCOVE NORTH BLOCK", []), ("AMBA-HO", []), ("ACPL - HO", []),
    ("ALL LOT - SUNDARVAN", ["SUNDARVAN PROJECT (ALL LOT)", "IT ALL LOT SUNDARVAN", "SUNDARVAN LAND DEV",
                             "Sundarvan", "ALL LOT SUNDARVAN PROJECT", "LOT-A SUNDARVAN", "LOT-F SUNDARVAN"]),
    ("ADLLP - MAINTENANCE SANGAM", ["ADLLP - Maintenance Sangam"]),
    ("ADLLP - MALL ROAD", ["ADLLP - Mall Road", "Mall Road"]),
    ("ALCOVE ESTATE", []),
]
# Words that never identify a project on their own.
_GENERIC = {"NEW", "KOLKATA", "ALCOVE", "THE", "IT", "PROJECT", "HO", "ALL", "LOT", "AND", "LAND", "DEV", "A", "F",
            "BLOCK", "ROAD"}
# Words that tell a sub-project from its parent (Triveni Mall / CAM from Triveni,
# ADLLP Maintenance Sangam from Sangam): needed for that project, preferred when present.
_QUALIFIERS = {"MALL", "MULTIPLEX", "CAM", "MAINTENANCE"}

_lock = threading.Lock()
_cache = {}


# ── who ─────────────────────────────────────────────────────────────────────
def _mine(scope):
    return {str(c).strip().upper() for c in [scope.me.get("emp_code"), *scope.me.get("aliases", [])] if c}


def _may_any(scope):
    return bool(scope.all_access or _mine(scope) & COORDINATORS)


def coordinators_for(project):
    """The PCs PC_PROJECT_MAP / PC_PROJECT_MAP_rfi give `project` (canonical name)."""
    out = {c for c, p in PC_PROJECT_MAP_RFI.items() if p == "*"}
    for key, codes in PC_PROJECT_MAP.items():
        k = re.sub(r"^NNEW", "NEW", key.upper())
        if _canonical_of(k) == project:
            out |= set(codes)
    return out


def _may(scope, project):
    return bool(scope.all_access or _mine(scope) & coordinators_for(project))


# ── project master ─────────────────────────────────────────────────────────
def _norm(s):
    return re.sub(r"\s+", " ", str(s or "")).strip().upper()


def _cached(key, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_S:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.time(), val)
    return val


def projects():
    """[(name, [aliases])] from alcovedb_2024.fms_project, in the portal's order."""
    def load():
        try:
            rows = tasks._q("SELECT project_name, aliases FROM alcovedb_2024.fms_project WHERE is_view = 1 "
                            "ORDER BY sort, project_name", limit=100)
        except tasks.mcp_client.NotConnected:
            raise
        except Exception:  # noqa: BLE001 - the master's last known state
            return [(n, list(a)) for n, a in FALLBACK_PROJECTS]
        out = []
        for r in rows:
            try:
                al = json.loads(r.get("aliases") or "[]") or []
            except (TypeError, ValueError):
                al = []
            name = str(r.get("project_name") or "").strip()
            if name:
                out.append((name, [str(a) for a in al if str(a).strip()]))
        return out or [(n, list(a)) for n, a in FALLBACK_PROJECTS]
    return _cached("projects", load)


def _canonical_of(value):
    v = _norm(value)
    for name, al in projects():
        if _norm(name) == v or any(_norm(a) == v for a in al):
            return name
    return None


def _words(s):
    return [w for w in re.sub(r"[^A-Z0-9]+", " ", _norm(s)).split() if w]


def resolve(text):
    """The fms_project name the asker means ('Sangam', 'triveni mall', 'curve')."""
    raw = _norm(text)
    if len(raw) < 3:
        raise tasks.ScopeError("Name the project, e.g. Sangam, Triveni, Triveni Mall, The Curve, Duets.")
    exact = _canonical_of(raw)
    if exact:
        return exact
    want = [w for w in _words(raw) if w not in ("PROJECT",)]
    cands = []
    for name, al in projects():
        for label in [name, *al]:
            words = set(_words(label))
            if want and all(w in words for w in want):
                cands.append(name)
                break
    cands = list(dict.fromkeys(cands))
    if len(cands) > 1:
        # 'Triveni' -> NEW KOLKATA - TRIVENI rather than its Mall / CAM: the one with the fewest extra words
        def extra(n):
            return len([w for w in _words(n) if w not in want and w not in ("NEW", "KOLKATA")])
        best = min(extra(n) for n in cands)
        top = [n for n in cands if extra(n) == best]
        if len(top) == 1:
            return top[0]
        raise tasks.ScopeError("Which project: " + "; ".join(cands) + "?")
    if cands:
        return cands[0]
    if "PRAYAG" in want:
        raise tasks.ScopeError("Prayag is not on the portal's project master (alcovedb_2024.fms_project): it is a "
                               "sales-only project, so it has no FMS / bill / site data to report.")
    raise tasks.ScopeError("No project like that on the portal's project master. Projects: "
                           + ", ".join(n for n, _ in projects()) + ".")


def values_of(project):
    """Every spelling a row may carry for `project` (name + aliases), upper-case."""
    for name, al in projects():
        if name == project:
            vals = {_norm(name), *(_norm(a) for a in al)}
            if _norm(name) == "NEW KOLKATA - SANGAM":
                vals.add("NNEW KOLKATA - SANGAM")
            return sorted(v for v in vals if v)
    return [_norm(project)]


def keywords(project):
    """Distinctive words for text matching (scaffolding location, ticket titles)."""
    vals = values_of(project)
    return sorted({w for v in vals for w in _words(v)
                   if w not in _GENERIC and w not in _QUALIFIERS and len(w) >= 4})


def qualifiers(project):
    return sorted(set(_words(project)) & _QUALIFIERS)


def _lit(s):
    return "'" + re.sub(r"[^A-Za-z0-9 &\-().,/]", "", str(s)) + "'"


def _in(vals):
    return ",".join(_lit(v) for v in vals)


def _t(expr):
    return tasks._txt(expr)


def _proj_match(col, vals):
    return f"UPPER(TRIM({_t(col)})) IN ({_in(vals)})"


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


def _fmt(d):
    return d.strftime("%d %b %Y") if d else None


def _days(d, now):
    return (now - d).days if d and d < now else 0


def _pc():
    from features import pc_desk
    return pc_desk


def _ins():
    from features import insights
    return insights


def _map_project(pv, db=""):
    if db and db.lower() in SCHEMA_PROJECT:
        return SCHEMA_PROJECT[db.lower()]
    return _canonical_of(pv)


# ── sections ───────────────────────────────────────────────────────────────
def _fms_where(db, cols):
    pc = _pc()
    where = [pc.PC_PENDING_WHERE.get(db, "LOWER(`status`) = 'pending'")]
    if "current_stage" in cols:
        where += ["`current_stage` NOT IN ('Completed', 'Estimation')", "UPPER(TRIM(`current_stage`)) <> 'STOP'"]
    if "is_view" in cols:
        where.append("`is_view` = 1")
    if "planned_end_time" in cols:
        where.append(f"(`planned_end_time` IS NULL OR `planned_end_time` >= '{PC_MIN_DEADLINE:%Y-%m-%d}')")
    return where


def _fms_dbs(vals):
    """[(db, cols, project-filter-sql or None)] of FMS schemas that can be tied to a project."""
    out = []
    for db, cols in sorted(_pc()._desk_dbs().items()):
        if "task_id" not in cols or "status" not in cols:
            continue
        if db.lower() in SCHEMA_PROJECT:
            if vals is None or _norm(SCHEMA_PROJECT[db.lower()]) in vals:
                out.append((db, cols, None))
        elif "project" in cols:
            out.append((db, cols, _proj_match("`project`", vals) if vals is not None else None))
    return out


def _fms_counts(vals):
    """Pending FMS steps grouped by (db, fms_name, step, project value)."""
    branches = []
    for db, cols, pf in _fms_dbs(vals):
        where = _fms_where(db, cols) + ([pf] if pf else [])
        planned = "`planned_end_time`" if "planned_end_time" in cols else "NULL"
        fms = "`fms_name`" if "fms_name" in cols else "NULL"
        stage = "`current_stage`" if "current_stage" in cols else "NULL"
        proj = "`project`" if "project" in cols else "NULL"
        branches.append(
            f"SELECT {_t(repr(db))} AS db, {_t(fms)} AS fms, {_t(stage)} AS stage, {_t(proj)} AS pv, "
            f"COUNT(*) AS n, SUM({planned} < NOW()) AS overdue, MIN({planned}) AS oldest_due "
            f"FROM `{db}`.`tasks` WHERE {' AND '.join(where)} GROUP BY 1, 2, 3, 4")
    return _pc()._union(branches)


def _fms_oldest(vals, n=3):
    branches = []
    for db, cols, pf in _fms_dbs(vals):
        if "planned_end_time" not in cols:
            continue
        where = _fms_where(db, cols) + ([pf] if pf else []) + ["`planned_end_time` < NOW()"]
        pc = _pc()
        doer = pc._pick(cols, *pc._DOER_COLS)
        fms = "`fms_name`" if "fms_name" in cols else "NULL"
        stage = "`current_stage`" if "current_stage" in cols else "NULL"
        branches.append(
            f"(SELECT {_t(repr(db))} AS db, {_t('`task_id`')} AS task_id, {_t(pc._label_expr(db, cols))} AS task, "
            f"{_t(fms)} AS fms, {_t(stage)} AS stage, `planned_end_time` AS planned, "
            f"{_t(f'`{doer}`' if doer else 'NULL')} AS doer FROM `{db}`.`tasks` WHERE {' AND '.join(where)} "
            f"ORDER BY `planned_end_time` LIMIT {int(n)})")
    return _pc()._union(branches)


def _bills(vals):
    pf = f"AND {_proj_match('t.project', vals)}" if vals is not None else ""
    return tasks._q(f"""
        SELECT IF(t.transaction_id >= {tasks.BWMS_BASE}, 'Billing Data', 'ERP Bill') AS kind,
               {_t('t.to_user_category')} AS stage, {_t('t.project')} AS pv,
               COUNT(*) AS n, SUM(t.planned_time < NOW()) AS overdue, MIN(t.planned_time) AS oldest_due
          FROM bill_erp_data.task_updates t
         WHERE {tasks.BILL_PENDING} {pf}
         GROUP BY 1, 2, 3""", database="bill_erp_data", limit=2000)


def _rfi(vals):
    pf = f"AND {_proj_match('r.project', vals)}" if vals is not None else ""
    return tasks._q(f"""
        SELECT CASE WHEN r.link2 IS NULL THEN 'LINK2' ELSE 'LINK3' END AS stage, {_t('r.project')} AS pv,
               COUNT(*) AS n, SUM(r.check_datetime < NOW()) AS overdue, MIN(r.check_datetime) AS oldest_due
          FROM rfi.rfi r
         WHERE (r.status IS NULL OR r.status <> 'Approved') AND (r.link2 IS NULL OR r.link3 IS NULL) {pf}
         GROUP BY 1, 2""", database="rfi", limit=1000)


def _gate(vals):
    pc = _pc()
    pf = f"AND {_proj_match('g.project', vals)}" if vals is not None else ""
    return tasks._q(f"""
        SELECT {pc.GATE_LINK_SQL} AS stage, {_t('g.project')} AS pv, COUNT(DISTINCT g.task_id) AS n,
               COUNT(DISTINCT CASE WHEN {pc.GATE_PLANNED_SQL} < NOW() THEN g.task_id END) AS overdue,
               MIN({pc.GATE_PLANNED_SQL}) AS oldest_due
          FROM gate_in_out.gate_in_out g
         WHERE {pc.GATE_WHERE_SQL} {pf}
         GROUP BY 1, 2""", database="gate_in_out", limit=1000)


def _purchase(vals):
    from features import purchase
    pf = f"AND {_proj_match('t.project', vals)}" if vals is not None else ""
    done = ",".join(_lit(s) for s in purchase.DONE_STATUSES)
    return tasks._q(f"""
        SELECT TRIM(t.current_stage) AS stage, {_t('t.project')} AS pv, COUNT(*) AS n,
               SUM(t.planned_end_time < NOW()) AS overdue, MIN(t.planned_end_time) AS oldest_due
          FROM {purchase.DB}.tasks t
         WHERE t.is_view = 1 AND TRIM(COALESCE(t.current_stage,'')) <> 'STOP'
           AND COALESCE(t.status,'') NOT IN ({done}) {pf}
         GROUP BY 1, 2""", database=purchase.DB, limit=1000)


def _scaffolding():
    return tasks._q("""
        SELECT TRIM(location_of_use) AS loc, TRIM(materials_name) AS m,
               SUM(GREATEST(IFNULL(issue_qty,0) - IFNULL(step4_RECEIVED_QTY,0), 0)) AS qty, COUNT(*) AS reqs,
               MIN(created_at) AS oldest
          FROM requisition_issue.tasks
         WHERE is_view = 1 AND IFNULL(issue_qty,0) > IFNULL(step4_RECEIVED_QTY,0)
         GROUP BY 1, 2""", database="requisition_issue", limit=2000)


def _tickets():
    return tasks._q("""
        SELECT id, task_name, status, solver_emp_code AS doer, COALESCE(new_complete_date, complete_date) AS due
          FROM alcovedb_2024.support_tickets
         WHERE status IN ('Pending', 'Revision', 'Re-Open')
         ORDER BY id DESC""", limit=3000)


def _text_project(text):
    """The project a free text (location, ticket title) names, by distinctive words; None if unclear.
    'Triveni tower 3' -> NEW KOLKATA - TRIVENI; 'Triveni mall' -> the Mall; 'Sangam' never the ADLLP one."""
    t = set(_words(text))
    hits = []
    for name, _al in projects():
        kw, ql = keywords(name), qualifiers(name)
        k = sum(w in t for w in kw)
        q = sum(w in t for w in ql)
        if k and (q or not ql):
            hits.append((name, q, k))
    if not hits:
        return None
    hits.sort(key=lambda h: (-h[1], -h[2]))
    if len(hits) > 1 and hits[0][1:] == hits[1][1:]:
        return None
    return hits[0][0]


# ── assembling ─────────────────────────────────────────────────────────────
def _run(label, fn, failed):
    try:
        return fn()
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001 - one source failing must not hide the rest
        failed.append(f"{label}: {str(exc)[:140]}")
        return None


def _stage_rows(rows, now, label_fn=lambda r: r.get("stage") or "-"):
    by = {}
    for r in rows or []:
        k = label_fn(r)
        x = by.setdefault(k, {"stage": k, "open": 0, "overdue": 0, "_old": None})
        x["open"] += _int(r.get("n"))
        x["overdue"] += _int(r.get("overdue"))
        d = _dt(r.get("oldest_due"))
        if d and (x["_old"] is None or d < x["_old"]):
            x["_old"] = d
    out = sorted(by.values(), key=lambda x: (-x["overdue"], -x["open"]))
    for x in out:
        d = x.pop("_old")
        x["oldest_due"] = _fmt(d)
        x["oldest_days_over"] = _days(d, now)
    return out


def _section(title, rows, now, label_fn=lambda r: r.get("stage") or "-", note=""):
    if rows is None:
        return None
    st = _stage_rows(rows, now, label_fn)
    return {"title": title, "open": sum(x["open"] for x in st), "overdue": sum(x["overdue"] for x in st),
            "by_stage": st[:15], **({"note": note} if note else {})}


def health(scope, project_text):
    project = resolve(project_text)
    if not _may(scope, project):
        raise tasks.ScopeError("The project card is for the full-access team and the project's coordinators "
                               "(the portal has no project-head list).")
    return _cached(("one", project), lambda: _build(project))


def _build(project):
    now = tasks.now().replace(tzinfo=None)
    vals = values_of(project)
    failed = []
    ins = _ins()
    sections = {}

    rows = _run("FMS", lambda: _fms_counts(vals), failed)
    if rows is not None:
        rows, errs = rows
        failed += errs
        steps = _run("FMS steps", ins.fms_steps, failed) or {}

        def fms_label(r):
            return ins._title_of(r["db"], r.get("fms"))
        by_fms = {}
        for r in rows:
            by_fms.setdefault(fms_label(r), []).append(r)
        fms_out = []
        for title, rs in by_fms.items():
            def step_label(r, db=rs[0]["db"]):
                code = str(r.get("stage") or "").strip()
                t = (steps.get((db, code.upper())) or {}).get("title")
                return f"{code} {t}".strip() if t else (code or "-")
            st = _stage_rows(rs, now, step_label)
            fms_out.append({"fms": title, "open": sum(x["open"] for x in st),
                            "overdue": sum(x["overdue"] for x in st), "steps": st[:10]})
        fms_out.sort(key=lambda x: (-x["overdue"], -x["open"]))
        oldest = _run("FMS oldest", lambda: _fms_oldest(vals), failed)
        items = []
        if oldest is not None:
            o_rows, errs = oldest
            failed += errs
            o_rows.sort(key=lambda r: _dt(r.get("planned")) or datetime.max)
            o_rows = o_rows[:8]
            codes = {c for r in o_rows for c in re.split(r"[,\s]+", str(r.get("doer") or "").upper())
                     if tasks._CODE_RE.match(c)}
            names = tasks.names_for(sorted(codes)) if codes else {}
            for r in o_rows:
                p = _dt(r.get("planned"))
                doer = next((c for c in re.split(r"[,\s]+", str(r.get("doer") or "").upper())
                             if tasks._CODE_RE.match(c)), "")
                items.append({"fms": ins._title_of(r["db"], r.get("fms")), "db": r["db"], "task_id": r.get("task_id"),
                              "task": str(r.get("task") or "")[:90], "step": r.get("stage"),
                              "with": names.get(doer, doer) or None, "due": _fmt(p), "days_over": _days(p, now)})
        sections["fms"] = {"title": "Open FMS tasks", "open": sum(x["open"] for x in fms_out),
                           "overdue": sum(x["overdue"] for x in fms_out), "by_fms": fms_out[:20],
                           "oldest_overdue": items}

    b = _run("Bills", lambda: _bills(vals), failed)
    sections["bills"] = _section("Bills stuck (ERP Bill / Billing Data)", b, now,
                                 lambda r: f"{r.get('kind')}: {r.get('stage') or '-'}",
                                 "Pending only while the ERP still shows it pending; Godown excluded "
                                 "(Master Pending rule).")
    sections["rfi"] = _section("Open RFIs", _run("RFI", lambda: _rfi(vals), failed), now,
                               lambda r: {"LINK2": "Link-2 (check)", "LINK3": "Link-3 (approval)"}.get(
                                   r.get("stage"), r.get("stage") or "-"),
                               "Age from the RFI's check date.")
    g = _run("Gate In/Out", lambda: _gate(vals), failed)
    pc = _pc()
    sections["gate"] = _section("Gate In/Out pending links", g, now,
                                lambda r: f"{r.get('stage') or '-'} " + pc.LINK_WISE_DESCRIPTION.get(
                                    str(r.get("stage") or "").lower().replace("-", ""), ""),
                                "Exceptions = links whose planned time has passed (the overdue column).")
    from features import purchase
    sections["purchase"] = _section("Pending purchase (Purchase FMS)", _run("Purchase", lambda: _purchase(vals),
                                                                           failed), now,
                                    lambda r: (purchase._GROUP_OF.get(str(r.get("stage") or ""), (None, None))[1]
                                               or str(r.get("stage") or "-")))

    sc = _run("Scaffolding", _scaffolding, failed)
    if sc is not None:
        mine = [r for r in sc if _text_project(r.get("loc")) == project]
        locs = {}
        for r in mine:
            x = locs.setdefault(r.get("loc") or "-", {"location": r.get("loc") or "-", "materials": {}, "qty": 0})
            q = float(r.get("qty") or 0)
            x["materials"][r.get("m") or "-"] = x["materials"].get(r.get("m") or "-", 0) + q
            x["qty"] += q
        sections["scaffolding"] = {
            "title": "Scaffolding out on site", "locations": [
                {"location": v["location"], "qty": round(v["qty"], 2),
                 "materials": [{"material": k, "qty": round(q, 2)} for k, q in sorted(v["materials"].items())]}
                for v in sorted(locs.values(), key=lambda v: -v["qty"])][:10],
            "note": "Requisitions carry a location of use, not a project: matched on the location's words."}

    tk = _run("Support tickets", _tickets, failed)
    if tk is not None:
        mine = [r for r in tk if _text_project(r.get("task_name")) == project]
        over = [r for r in mine if (_dt(r.get("due")) or datetime.max) < now]
        mine.sort(key=lambda r: _dt(r.get("due")) or datetime.max)
        names = tasks.names_for(sorted({str(r.get("doer") or "").strip().upper() for r in mine[:5]
                                        if tasks._CODE_RE.match(str(r.get("doer") or "").strip().upper())}))
        sections["tickets"] = {
            "title": "Open support tickets naming the project", "open": len(mine), "overdue": len(over),
            "oldest": [{"ticket": f"ST-{r['id']}", "task": str(r.get("task_name") or "")[:90], "status": r.get("status"),
                        "with": names.get(str(r.get("doer") or "").strip().upper(), r.get("doer")),
                        "due": _fmt(_dt(r.get("due"))), "days_over": _days(_dt(r.get("due")), now)}
                       for r in mine[:5]],
            "note": "Support tickets have no project field: counted when the title names the project."}

    sections = {k: v for k, v in sections.items() if v is not None}
    return {"project": project, "as_of": now.strftime("%d %b %Y %H:%M"), "sections": sections,
            "headline": {k: {"open": v.get("open"), "overdue": v.get("overdue")} for k, v in sections.items()
                         if "open" in v},
            **({"sources_failed": failed[:6]} if failed else {}),
            "notes": ["Pending as on the Master Pending dashboard (deadlines before 1 Apr 2026 left out).",
                      "Matched on the project master's name and its old spellings (alcovedb_2024.fms_project)."]}


def health_all(scope):
    if not scope.all_access:
        raise tasks.ScopeError("The all-project comparison is for the full-access team.")
    return _cached(("all",), _build_all)


def _build_all():
    now = tasks.now().replace(tzinfo=None)
    failed = []
    table = {name: {"project": name, "fms_open": 0, "fms_overdue": 0, "bills_open": 0, "bills_overdue": 0,
                    "rfi_open": 0, "gate_overdue": 0, "purchase_open": 0, "scaffolding_out_qty": 0.0,
                    "tickets_naming": 0} for name, _ in projects()}
    unmapped = {}

    def add(rows, k_open, k_over=None, db_key=False):
        for r in rows or []:
            p = _map_project(r.get("pv"), r.get("db") if db_key else "")
            if not p or p not in table:
                key = str(r.get("pv") or "(blank)").strip()[:40]
                unmapped[key] = unmapped.get(key, 0) + _int(r.get("n"))
                continue
            if k_open:
                table[p][k_open] += _int(r.get("n"))
            if k_over:
                table[p][k_over] += _int(r.get("overdue"))

    res = _run("FMS", lambda: _fms_counts(None), failed)
    if res is not None:
        rows, errs = res
        failed += errs
        add(rows, "fms_open", "fms_overdue", db_key=True)
    add(_run("Bills", lambda: _bills(None), failed), "bills_open", "bills_overdue")
    add(_run("RFI", lambda: _rfi(None), failed), "rfi_open")
    add(_run("Gate In/Out", lambda: _gate(None), failed), None, "gate_overdue")
    add(_run("Purchase", lambda: _purchase(None), failed), "purchase_open")
    for r in _run("Scaffolding", _scaffolding, failed) or []:
        p = _text_project(r.get("loc"))
        if p in table:
            table[p]["scaffolding_out_qty"] += float(r.get("qty") or 0)
    for r in _run("Support tickets", _tickets, failed) or []:
        p = _text_project(r.get("task_name"))
        if p in table:
            table[p]["tickets_naming"] += 1
    rows = list(table.values())
    for x in rows:
        x["scaffolding_out_qty"] = round(x["scaffolding_out_qty"], 2)
    rows.sort(key=lambda x: -(x["fms_overdue"] + x["bills_overdue"] + x["gate_overdue"]))
    top_unmapped = sorted(unmapped.items(), key=lambda kv: -kv[1])[:8]
    return {"as_of": now.strftime("%d %b %Y %H:%M"), "projects": rows,
            **({"not_on_project_master": [{"value": k, "open": v} for k, v in top_unmapped]} if top_unmapped else {}),
            **({"sources_failed": failed[:6]} if failed else {}),
            "notes": ["Sorted by overdue FMS + bills + gate links.",
                      "'not_on_project_master': open rows whose project value matches no project or alias "
                      "(e.g. FMS without a project, Budget Actual stream letters of other schemas)."]}


# ── PDF ─────────────────────────────────────────────────────────────────────
def _pdf(card, scope):
    import pdf_report
    secs = []
    s = card["sections"]
    head = [[v["title"], v.get("open", ""), v.get("overdue", "")] for v in s.values() if "open" in v]
    secs.append({"heading": "At a glance", "table": {"columns": ["Area", "Open", "Overdue"], "rows": head}})
    if "fms" in s:
        rows = [[f["fms"], st["stage"], st["open"], st["overdue"], st["oldest_due"] or "", st["oldest_days_over"]]
                for f in s["fms"]["by_fms"] for st in f["steps"]]
        secs.append({"heading": "Open FMS tasks by FMS and step", "table": {
            "columns": ["FMS", "Step", "Open", "Overdue", "Oldest due", "Days over"], "rows": rows}})
        if s["fms"]["oldest_overdue"]:
            secs.append({"heading": "Oldest overdue FMS items", "table": {
                "columns": ["FMS", "Task #", "Task", "Step", "With", "Due", "Days over"],
                "rows": [[x["fms"], x["task_id"], x["task"], x["step"], x["with"] or "", x["due"] or "", x["days_over"]]
                         for x in s["fms"]["oldest_overdue"]]}})
    for k in ("bills", "rfi", "gate", "purchase"):
        if k in s:
            secs.append({"heading": s[k]["title"], "text": s[k].get("note", ""), "table": {
                "columns": ["Stage / desk", "Open", "Overdue", "Oldest due", "Days over"],
                "rows": [[x["stage"], x["open"], x["overdue"], x["oldest_due"] or "", x["oldest_days_over"]]
                         for x in s[k]["by_stage"]]}})
    if "scaffolding" in s:
        secs.append({"heading": s["scaffolding"]["title"], "text": s["scaffolding"]["note"], "table": {
            "columns": ["Location", "Material", "Qty out"],
            "rows": [[l["location"], m["material"], m["qty"]] for l in s["scaffolding"]["locations"]
                     for m in l["materials"]]}})
    if "tickets" in s:
        secs.append({"heading": s["tickets"]["title"], "text": s["tickets"]["note"], "table": {
            "columns": ["Ticket", "Task", "Status", "With", "Due", "Days over"],
            "rows": [[x["ticket"], x["task"], x["status"], x["with"] or "", x["due"] or "", x["days_over"]]
                     for x in s["tickets"]["oldest"]]}})
    if card.get("sources_failed"):
        secs.append({"heading": "Not available", "text": "\n".join(card["sources_failed"])})
    return pdf_report.build(f"Project health - {card['project']}", f"As of {card['as_of']}", secs,
                            prepared_for=scope.me.get("name", ""))


def _pdf_all(data, scope):
    import pdf_report
    cols = ["Project", "FMS open", "FMS overdue", "Bills open", "Bills overdue", "RFIs open", "Gate overdue",
            "Purchase open", "Scaffolding out", "Tickets"]
    keys = ["project", "fms_open", "fms_overdue", "bills_open", "bills_overdue", "rfi_open", "gate_overdue",
            "purchase_open", "scaffolding_out_qty", "tickets_naming"]
    return pdf_report.build("Project health - all projects", f"As of {data['as_of']}",
                            [{"heading": "Comparison", "text": " ".join(data["notes"]),
                              "table": {"columns": cols, "rows": [[r[k] for k in keys] for r in data["projects"]]}}],
                            prepared_for=scope.me.get("name", ""))


def _attach(state, data, name):
    files = state.setdefault("files", [])
    if len(files) < 5:
        files.append((data, name, "application/pdf"))


# ── plug-in ─────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "project_health", "who": _may_any,
     "description": "One-page health card of ONE project (Sangam, Triveni, Triveni Mall, Triveni CAM, The Curve, "
                    "Duets, Crown, Luxuria, North Block, Sundarvan ...): open FMS tasks by FMS and step with "
                    "overdue counts and the oldest overdue items, bills stuck by desk, open RFIs, Gate In/Out "
                    "pending links, pending purchase by stage, scaffolding out on site, open tickets naming the "
                    "project. pdf=true attaches the card as a PDF.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "Project name as the asker said it."},
         "pdf": {"type": "boolean"}}, "required": ["project"], "additionalProperties": False}},
    {"name": "project_health_all", "who": "full",
     "description": "Comparison table across every project on the project master: FMS open / overdue, bills, "
                    "RFIs, Gate In/Out overdue links, purchase, scaffolding, tickets. pdf=true attaches it.",
     "input_schema": {"type": "object", "properties": {"pdf": {"type": "boolean"}},
                      "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "project_health":
        card = health(scope, args.get("project"))
        if args.get("pdf"):
            _attach(state, _pdf(card, scope), f"Project_health_{re.sub(r'[^A-Za-z0-9]+', '_', card['project'])}.pdf")
            return {**card, "pdf": "attached"}
        return card
    if name == "project_health_all":
        data = health_all(scope)
        if args.get("pdf"):
            _attach(state, _pdf_all(data, scope), "Project_health_all.pdf")
            return {**data, "pdf": "attached"}
        return data
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
