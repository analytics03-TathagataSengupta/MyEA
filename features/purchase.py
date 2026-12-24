"""
Purchase indent / PO tracking (read-only).

Portal sources (New Intrasite V2):
  * purchase_indent.py: the ERP requisition feed. requisitions (every ERP
    indent), purchase_dashboard (Indent Update / Remarks dashboards, status
    'PO Pending', allocate_to), aggregated_requisitions, update_log; one FMS
    task per material + approval date + category + project is raised on the
    FMS Engine (aggregate_to_tasks_purchase_dashboard, purchase_indent.py:933;
    task columns requisition_ids / requisition_no).
  * erp_purchase_api.py: the Purchase FMS (fms_key fms_purchase_full_process,
    schema fms_purchase_26): Purchase P2-P9 (+ A1 allocation), Rate Approval
    RA1-RA2, PO to Delivery PD1-PD6, PO Rectification PR1-PR5, PO
    Cancellation PC1-PC2. Steps are WORKED in the Construction ERP
    (erp_purchase_api.py:8-15); ERP indents raised through the API are linked
    in alcovedb_2024.erp_purchase_link (erp_ref 'IND-123' -> task_id).

Who sees what (mirrors the portal):
  * Every task / indent: the FMS Engine's "view all" (fms_engine.py:2975
    fms_can_view_all: fms_access admin / designer, fms_definition_access
    viewer / superuser of this FMS), the Indent Update dashboard's users
    (purchase_indent.py:75-77: AR000326, AR000773, AR000623 and the All
    Access Admins FMS_VIEW_CANCEL_ONLY, APP.py:33201) and the bot's
    full-access list (who already read every schema with the data tools).
  * Everyone else: the engine's 'involved' rule (fms_engine.py:5989-6005):
    tasks where they are the doer, in the pool, the raiser or the HOD of the
    doer; plus requisitions allocated to them on the Indent Remarks dashboard
    (purchase_indent.py:1101-1104, allocate_to = me).
Nothing here writes.
"""

import re
import time
from datetime import datetime

import tasks

NAME = "purchase"
PROMPT = ("- Purchase indents / POs: purchase_indent_status for one indent (ERP requisition no., "
          "IND-ref or Purchase FMS task id); purchase_list for pending indents / PO status by project, "
          "material or stage. Read-only: the steps are worked in the Construction ERP.")

FMS_KEY = "fms_purchase_full_process"
DB = "fms_purchase_26"

# purchase_indent.py:75-77 (Indent Update dashboard)
INDENT_DASH_USERS = {"AR000326", "AR000773", "AR000623"}
# APP.py:33201 FMS_VIEW_CANCEL_ONLY (All Access Admins: see everything)
FMS_VIEW_CANCEL_ONLY = {"AR000623", "AR000773", "AR000367", "AR002251", "AR002252", "AR001982", "AR002219"}
# fms_engine.py:128 DONE_STATUSES (+ this FMS's closed_statuses 'Canceled')
DONE_STATUSES = ("Completed", "Cancelled", "Done", "Returned", "Canceled", "Stopped")

GROUPS = [  # erp_purchase_api.py:5-6
    ("purchase", "Purchase (indent -> CSQ -> PO)", ("A1", "P2", "P3", "P4A", "P4B", "P5", "P6", "P7", "P8", "P9")),
    ("rate_approval", "Rate Approval", ("RA1", "RA2")),
    ("po_to_delivery", "PO to Delivery", ("PD1", "PD2", "PD3", "PD4", "PD5", "PD6")),
    ("rectification", "PO Rectification", ("PR1", "PR2", "PR3", "PR4", "PR5")),
    ("cancellation", "PO Cancellation", ("PC1", "PC2")),
]
_GROUP_OF = {s: (k, label) for k, label, steps in GROUPS for s in steps}
READ_ONLY_NOTE = ("Read-only: the Purchase FMS steps are worked in the Construction ERP, which completes "
                  "the same step on Intrasite (erp_purchase_api.py).")

_TASK_COLS = ("t.task_id, t.task_name, t.material_name, t.material_category, t.project, t.total_approved_qty, "
              "t.total_modified_qty, t.unit, t.requisition_ids, t.requisition_no, t.approval_date, "
              "t.approval_date_all, t.requirement_date, t.current_stage, t.status, t.planned_end_time, "
              "t.actual_emp_code, t.emp_code AS pool, t.created_emp_code, t.po_no, t.csq_no, t.po_delivery_date, "
              "t.po_revised_delivery_date, t.created_at, t.is_view, "
              "alcovedb_2024.emp_name(t.actual_emp_code) AS doer_name")

_cache = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def _lit(s):
    """A literal of safe characters only (run_query has no binding)."""
    return "'" + re.sub(r"[^A-Za-z0-9 _\-/.&()]", "", str(s)) + "'"


def _like(text):
    words = re.sub(r"[^A-Za-z0-9 .&/\-]", " ", str(text or "")).split()
    if not words or sum(len(w) for w in words) < 2:
        return None
    return "'%" + "%".join(words) + "%'"


def _mine(scope):
    return sorted({scope.me["emp_code"], *scope.me.get("aliases", [])})


# ── visibility ──────────────────────────────────────────────────────────────
def _defn():
    def load():
        rows = tasks._q("SELECT fms_id, current_version FROM alcovedb_2024.fms_definition "
                        f"WHERE fms_key = '{FMS_KEY}'", limit=1)
        return rows[0] if rows else {}
    return _cached("defn", 600, load)


def _view_all_codes():
    """fms_engine.py:2975 fms_can_view_all, read live like _load_access (2929)."""
    def load():
        fid = int(_defn().get("fms_id") or 0)
        rows = tasks._q("SELECT emp_code FROM alcovedb_2024.fms_access WHERE is_view = 1 "
                        "AND role IN ('admin','designer')", limit=500)
        if fid:
            rows += tasks._q("SELECT emp_code FROM alcovedb_2024.fms_definition_access WHERE is_view = 1 "
                             f"AND fms_id = {fid} AND role IN ('viewer','superuser')", limit=500)
        return {str(r.get("emp_code") or "").strip().upper() for r in rows}
    return _cached("viewall", 60, load)


# Status is open to everyone (owner, 24-Dec-2026: "Any Task, bill, workflow status can be
# queried by anyone ... in all TWC, Workflow, Highrise"): every indent / PO task, read-only.
STATUS_OPEN = True


def can_view_all(scope):
    if STATUS_OPEN or scope.all_access:
        return True
    mine = set(_mine(scope))
    return bool(mine & (INDENT_DASH_USERS | FMS_VIEW_CANCEL_ONLY) or mine & _view_all_codes())


def _involved_sql(scope):
    """fms_engine.py:5989-6005 ('involved'): doer, pool, raiser, HOD of the doer."""
    lst = tasks._in_list(_mine(scope))
    # LOCATE, not FIND_IN_SET(REPLACE(..)): the MCP server refuses REPLACE, and
    # codes are fixed-width (AR + 6 digits), so a substring match is the same test.
    pool = " OR ".join(f"LOCATE('{c}', UPPER(COALESCE(t.emp_code,''))) > 0" for c in _mine(scope))
    return (f"(UPPER(TRIM(t.actual_emp_code)) IN ({lst}) OR {pool} "
            f"OR UPPER(TRIM(t.created_emp_code)) IN ({lst}) "
            f"OR UPPER(TRIM(COALESCE(alcovedb_2024.emp_hod(t.actual_emp_code), ''))) IN ({lst}))")


# ── formatting ──────────────────────────────────────────────────────────────
def _fmt(v):
    d = tasks._d(v)
    if not d:
        return None
    return d.strftime("%d %b %Y") if (d.hour, d.minute) == (0, 0) else d.strftime("%d %b %Y %H:%M")


def _dur(since):
    if not since:
        return None
    sec = int((tasks.now().replace(tzinfo=None) - since).total_seconds())
    if sec < 0:
        return None
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


def _num(v):
    try:
        f = float(v)
        return int(f) if f == int(f) else round(f, 2)
    except (TypeError, ValueError):
        return None


def _step_titles():
    def load():
        d = _defn()
        if not d:
            return {}
        rows = tasks._q("SELECT step_code, title FROM alcovedb_2024.fms_step WHERE "
                        f"fms_id = {int(d['fms_id'])} AND version = {int(d.get('current_version') or 1)} "
                        "AND COALESCE(is_view,1) = 1", limit=200)
        return {r["step_code"]: (r.get("title") or "").strip() for r in rows}
    return _cached("titles", 600, load)


def _state(r):
    st, stage = (r.get("status") or "").strip(), (r.get("current_stage") or "").strip()
    if str(r.get("is_view")) in ("0", "False"):
        return "Cancelled"
    if stage == "STOP" and st not in DONE_STATUSES:
        return "Completed"         # fms_engine.py _list_tasks: a stop step = finished
    return st or "Pending"


def _since(task_ids):
    """{(task_id, stage): last time the task reached that stage} from task_updates."""
    if not task_ids:
        return {}
    rows = tasks._q(f"SELECT task_id, to_stage, MAX(actual_time) AS t FROM {DB}.task_updates "
                    f"WHERE task_id IN ({','.join(str(int(i)) for i in task_ids)}) GROUP BY task_id, to_stage",
                    database=DB, limit=2000)
    return {(int(r["task_id"]), (r.get("to_stage") or "").strip()): tasks._d(r.get("t")) for r in rows}


def _task_out(r, titles, since):
    stage = (r.get("current_stage") or "").strip()
    state = _state(r)
    open_ = state not in DONE_STATUSES
    grp = _GROUP_OF.get(stage)
    out = {"task_id": int(r["task_id"]), "material": r.get("material_name"), "project": r.get("project"),
           "category": r.get("material_category"),
           "qty": _num(r.get("total_modified_qty")) or _num(r.get("total_approved_qty")), "unit": r.get("unit"),
           "indent_nos": r.get("requisition_ids") or r.get("requisition_no"),
           "indent_approved": _fmt(r.get("approval_date_all") or r.get("approval_date")),
           "required_by": _fmt(r.get("requirement_date")), "status": state}
    for k, label in (("csq_no", "csq_no"), ("po_no", "po_no")):
        if r.get(k):
            out[label] = r[k]
    if r.get("po_delivery_date"):
        out["po_delivery_date"] = _fmt(r["po_delivery_date"])
    if r.get("po_revised_delivery_date"):
        out["po_revised_delivery_date"] = _fmt(r["po_revised_delivery_date"])
    if not open_:
        out["stage"] = "Completed" if state in ("Completed", "Done", "Stopped") else state
        return out
    out["current_step"] = f"{stage} {titles.get(stage, '')}".strip()
    out["stage"] = grp[1] if grp else stage
    if r.get("doer_name") or r.get("actual_emp_code"):
        out["with"] = (r.get("doer_name") or r.get("actual_emp_code") or "").strip()
    s = since.get((out["task_id"], stage)) or tasks._d(r.get("created_at"))
    if s:
        out["at_this_step_since"] = _fmt(s)
        out["waiting"] = _dur(s)
    p = tasks._d(r.get("planned_end_time"))
    if p:
        out["deadline"] = _fmt(p)
        if p < tasks.now().replace(tzinfo=None):
            out["overdue_by"] = _dur(p)
    return out


# ── reads ───────────────────────────────────────────────────────────────────
def _tasks_where(scope, extra):
    where = list(extra)
    if not can_view_all(scope):
        where.append(_involved_sql(scope))
    return " AND ".join(where) or "1=1"


def indent_status(scope, ref):
    ref = (ref or "").strip()
    m = re.fullmatch(r"(?i)\s*IND\s*[-/# ]?\s*(\d{1,9})\s*", ref)
    t = re.fullmatch(r"(?i)\s*(?:task|pur|purchase|fms)?\s*[-#: ]?\s*(\d{1,9})\s*", ref)
    if not (m or t):
        raise tasks.ScopeError("Give the ERP indent / requisition number (e.g. 1157740), the IND-ref, "
                               "or the Purchase FMS task id.")
    conds, req_no = [], None
    if m:
        link = tasks._q(f"SELECT task_id FROM alcovedb_2024.erp_purchase_link WHERE erp_ref = 'IND-{int(m.group(1))}'",
                        limit=5)
        ids = [int(x["task_id"]) for x in link]
        conds.append(f"t.task_id IN ({','.join(map(str, ids))})" if ids
                     else f"t.requisition_no = 'IND-{int(m.group(1))}'")
    else:
        n = int(t.group(1))
        req_no = str(n)
        conds.append(f"(FIND_IN_SET('{n}', COALESCE(t.requisition_ids,'')) > 0 "
                     f"OR t.requisition_no = '{n}' OR t.task_id = {n})")
    view_all = can_view_all(scope)
    rows = tasks._q(f"SELECT {_TASK_COLS} FROM {DB}.tasks t WHERE {_tasks_where(scope, conds)} "
                    "ORDER BY t.task_id DESC", database=DB, limit=10)
    titles = _step_titles()
    since = _since([int(r["task_id"]) for r in rows])
    out_tasks = []
    for r in rows:
        x = _task_out(r, titles, since)
        x["history"] = _history(int(r["task_id"])) if len(rows) <= 3 else None
        if x["history"] is None:
            x.pop("history")
        out_tasks.append(x)
    indent = _requisition(scope, req_no, view_all) if req_no else None
    if not out_tasks and not indent:
        # Exists but not visible? Say so without details.
        hidden = tasks._q(f"SELECT COUNT(*) AS n FROM {DB}.tasks t WHERE {' AND '.join(conds)}",
                          database=DB, limit=1) if not view_all else []
        if hidden and int(hidden[0].get("n") or 0):
            raise tasks.ScopeError("That indent's Purchase task is not one you are involved in (doer, "
                                   "pool or HOD of the doer), so the portal does not show it to you.")
        raise tasks.ScopeError(f"No purchase indent or Purchase FMS task matches '{ref}'.")
    out = {"ref": ref, "tasks": out_tasks, "note": READ_ONLY_NOTE}
    if indent:
        out["indent"] = indent
        if not out_tasks:
            out["note"] = ("Approved in the ERP but no Purchase FMS task yet: the feed groups indents of the "
                           "last 7 days per material, approval date, category and project when the Indent "
                           "Update dashboard is refreshed. " + READ_ONLY_NOTE)
    return out


def _history(task_id):
    rows = tasks._q(f"SELECT from_stage, to_stage, decision, remark, actual_time, "
                    f"alcovedb_2024.emp_name(submit_id) AS by_name FROM {DB}.task_updates "
                    f"WHERE task_id = {int(task_id)} ORDER BY update_id DESC", database=DB, limit=12)
    titles = _step_titles()
    out = []
    for h in reversed(rows):
        frm = (h.get("from_stage") or "").strip()
        out.append({"step": f"{frm} {titles.get(frm, '')}".strip()[:90],
                    "to": (h.get("to_stage") or "").strip(),
                    "decision": h.get("decision") or None,
                    "remark": (str(h.get("remark") or "").strip()[:100] or None),
                    "by": h.get("by_name"), "at": _fmt(h.get("actual_time"))})
    return [{k: v for k, v in x.items() if v} for x in out]


def _requisition(scope, req_no, view_all):
    """The ERP indent itself (requisitions) and its Indent dashboard row."""
    req = tasks._q(f"SELECT requisition_id, material_name, material_category, project, approved_qty, unit, "
                   f"requisition_date, approval_date_all, requirement_date, approved_by, is_view "
                   f"FROM {DB}.requisitions WHERE requisition_id = '{req_no}'", database=DB, limit=1)
    dash = tasks._q(f"SELECT status, allocate_to, alcovedb_2024.emp_name(allocate_to) AS allocate_name, "
                    f"purchase_remarks, fqty_remarks FROM {DB}.purchase_dashboard "
                    f"WHERE requisition_id = '{req_no}' ORDER BY id DESC", database=DB, limit=1)
    if not req and not dash:
        return None
    d = dash[0] if dash else {}
    alloc = str(d.get("allocate_to") or "").strip().upper()
    if not view_all and alloc not in set(_mine(scope)):
        return None                         # purchase_indent.py:1101-1104
    r = req[0] if req else {}
    out = {"indent_no": req_no, "material": r.get("material_name"), "project": r.get("project"),
           "category": r.get("material_category"), "approved_qty": _num(r.get("approved_qty")),
           "unit": r.get("unit"), "raised_on": _fmt(r.get("requisition_date")),
           "approved_on": _fmt(r.get("approval_date_all")), "approved_by": r.get("approved_by"),
           "required_by": _fmt(r.get("requirement_date")),
           "in_current_erp_feed": str(r.get("is_view")) in ("1", "True") if r else None,
           "dashboard_status": d.get("status"), "allocated_to": d.get("allocate_name"),
           "purchase_remarks": d.get("purchase_remarks"), "fraction_remarks": d.get("fqty_remarks")}
    return {k: v for k, v in out.items() if v not in (None, "")}


def purchase_list(scope, project="", material="", stage="", status="pending", overdue_only=False):
    where = []
    pl, ml = _like(project), _like(material)
    if project and not pl:
        raise tasks.ScopeError("Give at least two letters of the project.")
    if material and not ml:
        raise tasks.ScopeError("Give at least two letters of the material.")
    if pl:
        where.append(f"(t.project LIKE {pl} OR t.task_name LIKE {pl})")
    if ml:
        where.append(f"(t.material_name LIKE {ml} OR t.material_category LIKE {ml})")
    stage = (stage or "").strip()
    grp = next((g for g in GROUPS if stage.lower() in (g[0], g[1].lower())), None)
    if grp:
        where.append(f"TRIM(t.current_stage) IN ({','.join(_lit(s) for s in grp[2])})")
    elif stage:
        code = re.sub(r"[^A-Za-z0-9]", "", stage).upper()
        if code not in _GROUP_OF:
            raise tasks.ScopeError("Stage: purchase, rate_approval, po_to_delivery, rectification, cancellation "
                                   "or a step code (P2 … PC2).")
        where.append(f"TRIM(t.current_stage) = '{code}'")
    if (status or "pending") == "pending":
        where += ["t.is_view = 1", "TRIM(t.current_stage) <> 'STOP'",
                  f"COALESCE(t.status,'') NOT IN ({','.join(_lit(s) for s in DONE_STATUSES)})"]
    if overdue_only:
        where.append("t.planned_end_time < NOW()")
    rows = tasks._q(f"SELECT {_TASK_COLS} FROM {DB}.tasks t WHERE {_tasks_where(scope, where)} "
                    "ORDER BY t.planned_end_time IS NULL, t.planned_end_time, t.task_id DESC",
                    database=DB, limit=300)
    titles = _step_titles()
    since = _since([int(r["task_id"]) for r in rows[:60]])
    items = [_task_out(r, titles, since) for r in rows]
    summary = {}
    for x in items:
        s = summary.setdefault(x.get("stage") or "?", {"stage": x.get("stage"), "tasks": 0, "overdue": 0})
        s["tasks"] += 1
        s["overdue"] += 1 if x.get("overdue_by") else 0
    return {"as_of": tasks.now().strftime("%d %b %Y %H:%M"),
            "filters": {k: v for k, v in (("project", project), ("material", material), ("stage", stage),
                                          ("status", status or "pending")) if v},
            "visible": "all purchase tasks" if can_view_all(scope) else "tasks you are involved in "
                       "(doer, pool or HOD of the doer)",
            "summary_by_stage": list(summary.values()), "tasks": items[:60],
            "not_listed": max(0, len(items) - 60), "note": READ_ONLY_NOTE}


# ── plug-in ─────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "purchase_indent_status", "who": "all",
     "description": "Where is a purchase indent / PO: the indent, its Purchase FMS task, current step (purchase, "
                    "rate approval, PO to delivery, rectification, cancellation), who has it, since when, deadline "
                    "and step history. Use for 'where is my indent 1157740', 'status of IND-10778', 'purchase task 3848'.",
     "input_schema": {"type": "object", "properties": {
         "ref": {"type": "string", "description": "ERP requisition / indent no., IND-ref, or Purchase FMS task id"}},
         "required": ["ref"], "additionalProperties": False}},
    {"name": "purchase_list", "who": "all",
     "description": "Purchase FMS tasks (pending by default) filtered by project, material and/or stage, with the "
                    "current step, who has it, waiting time and deadline, plus counts per stage. Use for 'pending "
                    "indents for Sangam', 'PO status for cement', 'what is in rate approval', overdue POs.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string"}, "material": {"type": "string"},
         "stage": {"type": "string", "description": "purchase | rate_approval | po_to_delivery | rectification | "
                                                    "cancellation | a step code like P5"},
         "status": {"type": "string", "enum": ["pending", "all"]},
         "overdue_only": {"type": "boolean"}}, "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "purchase_indent_status":
        return indent_status(scope, args.get("ref"))
    if name == "purchase_list":
        return purchase_list(scope, args.get("project", ""), args.get("material", ""), args.get("stage", ""),
                             args.get("status", "pending"), bool(args.get("overdue_only")))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
