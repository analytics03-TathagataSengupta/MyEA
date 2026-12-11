"""
Budget vs Actual (read-only): what the portal's Consolidated Budget Actual
FMS can say about each project's budget-vs-actual report.

What exists (New Intrasite V2):
  * Menu "Consolidated Budget Actual" (APP.py:1794-1809): one FMS Engine
    workflow per project - ba_sangam, ba_triveni, ba_triveni_mall, ba_curve,
    ba_duets - each in ONE schema fms_ba_<project> (docs/FMS_BA_SINGLE_DB.md;
    APP.py:916-934, 2285-2420). A monthly schedule raises the month task
    ("BAS-Nov-26", project 'ALL'); it splits into stream children (project
    'A'..'H', steps P1A..P1H: construction actual, income, selling cost,
    salary, trial balance, flats, department-wise ...), then P3 "PREPARE
    BUDGET VS ACTUAL FOR PREVIOUS MONTH AND UPTO PREVIOUS MONTH", P4 check,
    P6 CTC, P9 cash flow, P10 inflow / outflow, P6A "UPDATE TO SHREE AKS"
    (sql/fms_engine/11_bas_sangam_main_publish.sql step titles).
  * The schemas hold only the workflow: tasks / task_updates / pc_updates
    with stage, doer, deadline, remark and attachment
    (sql/fms_engine/17_ba_duets_schema.sql: "No extra column: the old Duets
    rows carry nothing a report reads beyond these"). The budget, committed
    and actual FIGURES are in the report files attached at the prepare
    steps; no table stores them per budget head (live search_objects
    'budget' over all 102 readable schemas, 11-Dec-2026: only the BOQ /
    New Task Creation budget-head lists, no amounts per head). So the
    portal has no "budget / committed / actual" definitions to copy, and
    % used, remaining and the >= 90 % / over-budget flags cannot be
    computed from its data.

So budget_vs_actual reports what the data supports - per project, the
latest months' Budget-vs-Actual report: which streams (heads) are in, where
the report is, who has it, overdue steps, and which prepare steps were
submitted with a file (the file can be sent with task_attachments) - and
says plainly that the figures are not stored. budget_alerts lists the
process alerts (overdue / unfinished reports); it flags no heads because
there are no figures to flag.

Who may use it (mirrors the engine dashboard /fms/ba_<project>): the bot's
full-access list, the All Access Admins FMS_VIEW_CANCEL_ONLY (APP.py:33201,
:33346), the engine's admins / designers (fms_access) and that FMS's
viewers / super users (fms_definition_access) - fms_engine.py:2975
fms_can_view_all, loaded like _load_access (:2929). Others (the 'involved'
rule, fms_engine.py:5989) see only their own steps, which the FMS pending
tools already show.
"""

import re
import time
from datetime import timedelta

import tasks

NAME = "budget_actual"
PROMPT = ("- Budget vs Actual (Sangam, Triveni, Triveni Mall, The Curve, Duets): budget_vs_actual shows each "
          "project's monthly Budget-vs-Actual report status (streams / heads in, step, who, overdue, report "
          "files); budget_alerts lists overdue reports. The portal stores NO budget / committed / actual "
          "figures per head (they are inside the attached report files): say so, never invent amounts or %.")

# APP.py:33201 FMS_VIEW_CANCEL_ONLY (All Access Admins)
FMS_VIEW_CANCEL_ONLY = frozenset({"AR000623", "AR000773", "AR000367", "AR002251", "AR002252",
                                  "AR001982", "AR002219"})
DONE = ("Completed", "Cancelled", "Done", "Returned", "Canceled", "Stopped")
# fms_key, schema, label (fms_menu_names.py MENU_LABELS), aliases (checked in order)
PROJECTS = [
    ("ba_triveni_mall", "fms_ba_triveni_mall", "Triveni Mall", ("triveni mall", "mall", "multiplex", "batm")),
    ("ba_sangam", "fms_ba_sangam", "Sangam", ("sangam", "bas")),
    ("ba_triveni", "fms_ba_triveni", "Triveni", ("triveni", "bat")),
    ("ba_curve", "fms_ba_curve", "The Curve", ("curve",)),
    ("ba_duets", "fms_ba_duets", "Alcove Duets", ("duets", "duet", "bad")),
]
FIGURES_NOTE = ("The portal stores no budget, committed or actual amounts per budget head: the Budget Actual "
                "FMS tables hold only the monthly workflow (step, doer, deadline, remark, attached file). The "
                "figures are in the report files attached at the PREPARE steps (P3 budget vs actual, P6 CTC, "
                "P9 cash flow, P10 inflow / outflow). So % used, remaining, >= 90 % and over-budget cannot be "
                "computed here.")
MONTHS_SHOWN = 2
LOOKBACK_DAYS = 130

_cache = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def _lit(s):
    return "'" + re.sub(r"[^A-Za-z0-9_]", "", str(s)) + "'"


def _mine(scope):
    return {str(c or "").strip().upper() for c in (scope.me.get("emp_code"), *scope.me.get("aliases", []))}


# ── access ──────────────────────────────────────────────────────────────────
def _engine_roles():
    """{fms_key: set(codes)} who may view all tasks, plus '*' for engine admins / designers."""
    def load():
        keys = ",".join(_lit(k) for k, *_ in PROJECTS)
        defs = tasks._q(f"SELECT fms_id, fms_key FROM alcovedb_2024.fms_definition WHERE fms_key IN ({keys})",
                        limit=20)
        out = {"*": {str(r.get("emp_code") or "").strip().upper() for r in tasks._q(
            "SELECT emp_code FROM alcovedb_2024.fms_access WHERE is_view = 1 AND role IN ('admin','designer')",
            limit=500)}}
        ids = {int(d["fms_id"]): d["fms_key"] for d in defs if d.get("fms_id")}
        if ids:
            for r in tasks._q("SELECT fms_id, emp_code FROM alcovedb_2024.fms_definition_access WHERE is_view = 1 "
                              f"AND role IN ('viewer','superuser') AND fms_id IN ({','.join(map(str, ids))})",
                              limit=1000):
                k = ids.get(int(r.get("fms_id") or 0))
                if k:
                    out.setdefault(k, set()).add(str(r.get("emp_code") or "").strip().upper())
        return out
    return _cached("roles", 120, load)


def can_view(scope, fms_key):
    if scope.all_access or _mine(scope) & FMS_VIEW_CANCEL_ONLY:
        return True
    try:
        roles = _engine_roles()
    except Exception:  # noqa: BLE001 - unreadable roles: only the fixed lists
        return False
    mine = _mine(scope)
    return bool(mine & roles.get("*", set()) or mine & roles.get(fms_key, set()))


def may_use(scope):
    return any(can_view(scope, k) for k, *_ in PROJECTS)


def _projects(project):
    p = re.sub(r"[^a-z ]", " ", str(project or "").lower()).strip()
    if not p or p in ("all", "every", "all projects"):
        return list(PROJECTS)
    for row in PROJECTS:
        if any(a in p for a in row[3]):
            return [row]
    raise tasks.ScopeError("Budget vs Actual runs for Sangam, Triveni, Triveni Mall, The Curve and Duets. "
                           "Which project?")


# ── reads ───────────────────────────────────────────────────────────────────
def _titles(fms_key):
    def load():
        rows = tasks._q("SELECT s.step_code, s.title FROM alcovedb_2024.fms_step s JOIN alcovedb_2024.fms_definition d "
                        "ON d.fms_id = s.fms_id AND s.version = d.current_version "
                        f"WHERE d.fms_key = {_lit(fms_key)} AND COALESCE(s.is_view,1) = 1", limit=100)
        return {(r.get("step_code") or "").strip(): re.sub(r"\s+", " ", (r.get("title") or "").strip())
                for r in rows}
    try:
        return _cached(f"titles:{fms_key}", 3600, load)
    except Exception:  # noqa: BLE001
        return {}


def _fmt(v):
    d = tasks._d(v)
    if not d:
        return None
    return d.strftime("%d %b %Y") if (d.hour, d.minute) == (0, 0) else d.strftime("%d %b %Y %H:%M")


def _dur(since):
    if not since:
        return None
    sec = int((tasks.now() - since).total_seconds())
    if sec < 0:
        return None
    d, h = sec // 86400, sec % 86400 // 3600
    return f"{d}d {h}h" if d else f"{h}h"


def _done(r):
    st, stage = (r.get("status") or "").strip(), (r.get("current_stage") or "").strip()
    return st in DONE or stage in ("STOP", "Completed", "Done")


def _project_status(fms_key, db, label, head_words):
    titles = _titles(fms_key)
    since = tasks.now() - timedelta(days=LOOKBACK_DAYS)
    rows = tasks._q(
        "SELECT t.task_id, t.task_name, t.project, t.current_stage, t.status, t.planned_end_time, t.created_at, "
        "alcovedb_2024.emp_name(t.actual_emp_id) AS doer "
        f"FROM {db}.tasks t WHERE t.is_view = 1 AND t.created_at >= '{since:%Y-%m-%d %H:%M:%S}' "
        "ORDER BY t.task_id DESC", database=db, limit=200)
    months = {}
    for r in rows:
        m = (r.get("task_name") or "").strip() or f"task {r.get('task_id')}"
        months.setdefault(m, []).append(r)
    order = sorted(months, key=lambda m: max(tasks._d(x.get("created_at")) or since for x in months[m]),
                   reverse=True)[:MONTHS_SHOWN]
    now = tasks.now()
    prepare = {c for c, t in titles.items() if t.upper().startswith("PREPARE")}
    ids = [int(r["task_id"]) for m in order for r in months[m]]
    files = []
    if ids and prepare:
        files = tasks._q(
            "SELECT u.task_id, u.from_stage, u.actual_time, "
            "IF(COALESCE(u.attachment_path,'') <> '', 1, 0) AS has_file "
            f"FROM {db}.task_updates u WHERE u.task_id IN ({','.join(map(str, ids))}) "
            f"AND u.from_stage IN ({','.join(_lit(c) for c in sorted(prepare))}) ORDER BY u.actual_time DESC",
            database=db, limit=100)
    out_months = []
    for m in order:
        items = months[m]
        streams, open_steps = [], []
        for r in sorted(items, key=lambda x: (x.get("project") or "", int(x["task_id"]))):
            stage = (r.get("current_stage") or "").strip()
            proj = (r.get("project") or "").strip()
            done = _done(r)
            if len(proj) == 1 and proj.isalpha():
                topic = titles.get(f"P1{proj}") or ""
                streams.append({"stream": proj, "head": topic[:90] or None,
                                "state": "In" if done else f"At {stage} {titles.get(stage, '')}".strip(),
                                **({} if done else {"with": r.get("doer")})})
            if not done:
                x = {"task_id": int(r["task_id"]), "part": "stream " + proj if len(proj) == 1 else "month report",
                     "step": f"{stage} {titles.get(stage, '')}".strip(), "with": r.get("doer")}
                p = tasks._d(r.get("planned_end_time"))
                if p:
                    x["deadline"] = _fmt(p)
                    if p < now:
                        x["overdue_by"] = _dur(p)
                open_steps.append({k: v for k, v in x.items() if v})
        mids = {int(r["task_id"]) for r in items}
        rep = [{"step": f"{f.get('from_stage')} {titles.get(f.get('from_stage'), '')}".strip()[:90],
                "task_id": int(f["task_id"]), "submitted": _fmt(f.get("actual_time")),
                "file_attached": str(f.get("has_file")) in ("1", "True")}
               for f in files if int(f["task_id"]) in mids]
        entry = {"month": m, "state": "Completed" if not open_steps else "In progress",
                 "streams_in": sum(1 for s in streams if s["state"] == "In"), "streams": streams,
                 "open_steps": open_steps, "overdue_steps": sum(1 for x in open_steps if x.get("overdue_by")),
                 "reports_submitted": rep}
        if head_words:
            entry["head_streams"] = [s for s in streams if s.get("head") and any(
                w in s["head"].upper() for w in head_words)]
        out_months.append(entry)
    return {"project": label, "fms": fms_key, "fms_db": db, "months": out_months,
            **({} if out_months else {"note": f"No Budget Actual task in the last {LOOKBACK_DAYS} days."})}


def _guarded(scope, project):
    chosen = _projects(project)
    ok = [p for p in chosen if can_view(scope, p[0])]
    if not ok:
        raise tasks.ScopeError("The Budget Actual dashboards are shown to their FMS viewers, the FMS admins and "
                               "the All Access Admins only; you are not on that list for "
                               + ", ".join(p[2] for p in chosen) + ".")
    return ok, [p[2] for p in chosen if p not in ok]


def budget_vs_actual(scope, project="", head="", level=""):
    ok, hidden = _guarded(scope, project)
    head_words = [w for w in re.sub(r"[^A-Za-z ]", " ", str(head or "")).upper().split() if len(w) >= 3]
    projects = []
    for fms_key, db, label, _ in ok:
        try:
            projects.append(_project_status(fms_key, db, label, head_words))
        except Exception as e:  # noqa: BLE001 - one unreadable schema should not hide the rest
            projects.append({"project": label, "fms": fms_key,
                             "error": "could not be read just now" if "access" not in str(e).lower()
                             else "not readable from the bot's database login"})
    out = {"figures_available": False, "why": FIGURES_NOTE, "projects": projects,
           "report_files": "To send a submitted report file, call task_attachments(source='fms', fms_db=<fms_db>, "
                           "task_id=<task_id of the step>) and then send_attachment.",
           "as_of": tasks.now().strftime("%d %b %Y %H:%M")}
    if head:
        out["head_note"] = (f"'{head}': no per-head amounts are stored; head_streams shows the report stream(s) "
                            "whose title mentions it." + (" Sub-heads are not recorded at all."
                                                           if str(level or "").lower().startswith("sub") else ""))
    if hidden:
        out["not_shown"] = f"Not on your Budget Actual dashboards: {', '.join(hidden)}."
    return out


def budget_alerts(scope, project=""):
    ok, hidden = _guarded(scope, project)
    alerts = []
    for fms_key, db, label, _ in ok:
        try:
            st = _project_status(fms_key, db, label, [])
        except Exception:  # noqa: BLE001
            alerts.append({"project": label, "alert": "Budget Actual data could not be read just now."})
            continue
        for i, m in enumerate(st["months"]):
            for x in m["open_steps"]:
                if x.get("overdue_by"):
                    alerts.append({"project": label, "month": m["month"], "alert": "Overdue step",
                                   **{k: x[k] for k in ("part", "step", "with", "overdue_by", "task_id") if x.get(k)}})
            if i > 0 and m["state"] != "Completed":
                alerts.append({"project": label, "month": m["month"],
                               "alert": "Earlier month's report still not finished"})
    out = {"flagged_heads": [], "heads_flagging": "not possible: " + FIGURES_NOTE,
           "process_alerts": alerts, "count": len(alerts), "as_of": tasks.now().strftime("%d %b %Y %H:%M")}
    if hidden:
        out["not_shown"] = f"Not on your Budget Actual dashboards: {', '.join(hidden)}."
    return out


def _table(out):
    cols = ["Project", "Month", "State", "Streams in", "Open step", "With", "Overdue by"]
    rows = []
    for p in out.get("projects", []):
        for m in p.get("months", []):
            steps = m["open_steps"] or [{}]
            for x in steps:
                rows.append([p["project"], m["month"], m["state"], f"{m['streams_in']}/{len(m['streams'])}",
                             x.get("step", ""), x.get("with", ""), x.get("overdue_by", "")])
    return cols, rows


def _attach(scope, state, out, fmt):
    files = state.setdefault("files", [])
    if len(files) >= 5:
        raise tasks.ScopeError("At most 5 files per answer.")
    cols, rows = _table(out)
    if not rows:
        return {"file": None, "note": "Nothing to put in a file."}
    title = "Budget vs Actual - report status"
    who = f"{scope.me.get('name', '')} ({scope.me.get('emp_code', '')})"
    stamp = tasks.now().strftime("%Y%m%d_%H%M")
    if fmt == "excel":
        from features import excel_export
        if not excel_export.available():
            return {"file": None, "note": "Excel needs openpyxl on the bot server; offer a PDF."}
        data = excel_export.build(title, [("Status", cols, rows)], prepared_for=who)
        files.append((data, f"Budget_vs_Actual_status_{stamp}.xlsx", excel_export.XLSX_MIME))
    else:
        import pdf_report
        data = pdf_report.build(title, "Consolidated Budget Actual FMS", [
            {"heading": "Note", "text": FIGURES_NOTE},
            {"heading": "Report status", "table": {"columns": cols, "rows": rows}}], prepared_for=who)
        files.append((data, f"Budget_vs_Actual_status_{stamp}.pdf", "application/pdf"))
    return {"file": files[-1][1], "note": "The file goes out with your reply; say so briefly."}


TOOLS = [
    {"name": "budget_vs_actual", "who": may_use,
     "description": "Budget vs Actual for Sangam, Triveni, Triveni Mall, The Curve, Duets from the Consolidated "
                    "Budget Actual FMS: latest months' report per project - streams (heads) in, current step, "
                    "who has it, overdue steps, report files submitted. The portal stores NO budget / committed "
                    "/ actual amounts per head, so it cannot give % used or remaining: the reply says so. "
                    "format=pdf|excel attaches the status table.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "Sangam, Triveni, Triveni Mall, Curve, Duets or all"},
         "head": {"type": "string", "description": "Budget head the user asked about (e.g. salary, construction)"},
         "level": {"type": "string", "enum": ["head", "sub_head"]},
         "format": {"type": "string", "enum": ["none", "pdf", "excel"]}},
         "additionalProperties": False}},
    {"name": "budget_alerts", "who": may_use,
     "description": "Alerts across the Budget Actual projects: overdue report steps and unfinished earlier "
                    "months. Head-level flags (>= 90 % used, over budget) are not possible: no figures are "
                    "stored; the reply says so.",
     "input_schema": {"type": "object", "properties": {"project": {"type": "string"}},
                      "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "budget_vs_actual":
        out = budget_vs_actual(scope, args.get("project", ""), args.get("head", ""), args.get("level", ""))
        fmt = (args.get("format") or "none").lower()
        if fmt in ("pdf", "excel"):
            out["attachment"] = _attach(scope, state, out, fmt)
        return out
    if name == "budget_alerts":
        return budget_alerts(scope, args.get("project", ""))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
