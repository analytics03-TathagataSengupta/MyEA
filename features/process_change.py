"""
Process Change requests (New Intrasite V2/APP.py "Process Change Form",
APP.py:21548-22955, and process_change_links.py). Not an FMS Engine FMS: its
own table process_change_request_form.tasks (+ task_updates).

Visibility (dashboard_process_change, APP.py:21795):
  * see every request: PROCESS_CHANGE_ADMINS (APP.py:21597), the FMS
    "view + cancel only" IDs (FMS_VIEW_CANCEL_ONLY, APP.py:33201) and
    PROCESS_CHANGE_DECIDE_ALL (APP.py:21617);
  * everyone else: requests they submitted (submit_emp_id) or whose reporting
    director (the submitter's CURRENT Reporting_DOER_id, else the stored
    reporting_director_emp_id) is one they act for (_pc_acting_for,
    APP.py:22538: their own director codes, and as an EA their director's).
  * "Process Changes" for one FMS (process_changes_for, process_change_links.py)
    is shown on that FMS's dashboard to anyone who opens it: everyone.

Raise: the portal form (create_task_process_change, APP.py:21986). The bot
raises the FMS kind only (FMS name, problem, solution, and the supporting
document the form requires = the asker's last WhatsApp file); Checklist
changes need the hard copy and several doer/task fields: portal.
Accept / Reject / Complete need an attachment and stay in the portal.
"""

import re
import sys
from datetime import date, datetime
from pathlib import Path

import access
import config
import features
import tasks

NAME = "process_change"
TABLE = "process_change_request_form.tasks"
# APP.py:21597
PROCESS_CHANGE_ADMINS = {"AR000623", "AR002251", "AR001982", "AR002219", "AR001475", "AR001738"}
# APP.py:33201
FMS_VIEW_CANCEL_ONLY = {"AR000623", "AR000773", "AR000367", "AR002251", "AR002252", "AR001982", "AR002219"}
# APP.py:21617
PROCESS_CHANGE_DECIDE_ALL = {"AR000979", "AR002183"}
SEE_ALL = PROCESS_CHANGE_ADMINS | FMS_VIEW_CANCEL_ONLY | PROCESS_CHANGE_DECIDE_ALL

# The director expression of the dashboard query, verbatim (APP.py:21835)
_DIRECTOR = ("COALESCE(NULLIF(CONVERT(m.Reporting_DOER_id USING utf8mb4) COLLATE utf8mb4_0900_ai_ci, ''), "
             "CONVERT(t.reporting_director_emp_id USING utf8mb4) COLLATE utf8mb4_0900_ai_ci)")
_SELECT = (f"SELECT t.task_id, t.submit_emp_id, t.specialization, "
           f"alcovedb_2024.emp_name(t.submitted_by) AS raised_by, "
           f"COALESCE(NULLIF(m.Department, ''), t.department) AS department, t.project, "
           f"alcovedb_2024.emp_name({_DIRECTOR}) AS reporting_director, {_DIRECTOR} AS reporting_director_emp_id, "
           f"t.checklist_requirement, t.nature_of_change, t.fms_name, t.fms_keys, t.problem, t.solution, "
           f"t.current_stage, t.status, t.decision, t.decision_remark, alcovedb_2024.emp_name(t.decision_by) AS decided_by, "
           f"t.decision_date, t.approved_date, t.created_at, t.approved_attachment, t.decision_attachment, "
           f"t.fms_file, t.new_file, t.doer_file "
           f"FROM {TABLE} t LEFT JOIN alcovedb_2024.employee_master m "
           f"ON m.Emp_Code = t.submitted_by COLLATE utf8mb4_general_ci WHERE t.is_view = 1")
_FILE_COLS = (("approved_attachment", "Approval"), ("decision_attachment", "Decision"),
              ("fms_file", "FMS file"), ("new_file", "Checklist hard copy"), ("doer_file", "Doer file"))

PROMPT = """- Process Change requests: process_change_list ("my process changes", or the ones to decide as reporting director / EA), process_changes_for (all requests about one FMS), process_change_get (details, PDF, attachments). New FMS process change: the asker sends the supporting document on WhatsApp, then prepare_process_change_raise. Checklist changes and Accept / Reject / Complete are done in the portal (/dashboard_process_change)."""


def _links():
    """Vendored unchanged copy of the portal's process_change_links.py (its
    FMS-name rules; nothing that needs Flask is called)."""
    path = str(Path(__file__).resolve().parent.parent / "vendor" / "intrasite")
    if path not in sys.path:
        sys.path.insert(0, path)
    import process_change_links
    return process_change_links


def _mine(scope):
    return {scope.me["emp_code"], *scope.me.get("aliases", [])}


def _director_codes(code):
    """_pc_director_codes (APP.py:22531)."""
    code = str(code or "").strip().upper()
    n = access.PC_DIRECTORS.get(code)
    return {c for c, v in access.PC_DIRECTORS.items() if v == n} if n else ({code} if code else set())


def _acting_for(codes):
    """_pc_acting_for (APP.py:22538), over every code the asker holds."""
    out = set()
    for emp in codes:
        out |= _director_codes(emp) if emp in access.PC_DIRECTORS else {emp}
        for d in access.PC_DIRECTOR_EAS.get(emp, ()):
            out |= _director_codes(d)
    return out


def _sees_all(scope):
    return bool(_mine(scope) & SEE_ALL)


def _visible_where(scope):
    if _sees_all(scope):
        return ""
    return (f" AND (t.submit_emp_id IN ({tasks._in_list(_mine(scope))}) "
            f"OR {_DIRECTOR} IN ({tasks._in_list(_acting_for(_mine(scope)))}))")


def _closed(r):
    """task['_is_closed'] (APP.py:21880)."""
    return bool((r.get("decision") or "").strip()) or (r.get("status") or "").strip() in ("Completed", "Rejected")


def _fmt(v):
    if v in (None, ""):
        return ""
    if isinstance(v, (datetime, date)):
        return v.strftime("%d %b %Y")
    try:
        return datetime.fromisoformat(str(v).replace("Z", "")).strftime("%d %b %Y")
    except ValueError:
        return str(v)


def _state(r):
    if _closed(r):
        return (r.get("status") or r.get("decision") or "Closed").strip()
    return "Pending decision"


def _view(r, full=False):
    what = r.get("fms_name") if r.get("specialization") == "FMS" else \
        (r.get("checklist_requirement") or r.get("nature_of_change"))
    out = {"id": r.get("task_id"), "type": r.get("specialization"), "about": (what or "").strip(),
           "raised_by": r.get("raised_by"), "on": _fmt(r.get("created_at")), "status": _state(r),
           "reporting_director": r.get("reporting_director")}
    if r.get("decision"):
        out["decision"] = f"{r['decision']} by {r.get('decided_by') or '?'} on {_fmt(r.get('decision_date'))}"
    if full or r.get("specialization") == "FMS":
        out["problem"] = (r.get("problem") or "")[:600 if full else 160]
        out["solution"] = (r.get("solution") or "")[:600 if full else 160]
    if full:
        out.update(department=r.get("department"), project=r.get("project"), fms_keys=r.get("fms_keys"),
                   decision_remark=r.get("decision_remark"),
                   files=[label for col, label in _FILE_COLS if str(r.get(col) or "").strip()],
                   link=f"{config.INTRASITE_URL}/dashboard_process_change")
    return {k: v for k, v in out.items() if v not in ("", None, [])}


def _clean_text(s):
    return re.sub(r"[^A-Za-z0-9 ._/&-]", " ", str(s or "")).strip()


def _list(scope, args):
    box = (args.get("box") or "mine").lower()
    status = (args.get("status") or "any").lower()
    sql = _SELECT + _visible_where(scope)
    mine = _mine(scope)
    if box == "mine":
        sql += f" AND t.submit_emp_id IN ({tasks._in_list(mine)})"
    elif box == "to_decide":
        if not (mine & PROCESS_CHANGE_DECIDE_ALL):
            sql += f" AND {_DIRECTOR} IN ({tasks._in_list(_acting_for(mine))})"
        status = "open"
    elif box != "all":
        raise tasks.ScopeError("box must be mine, to_decide or all.")
    q = _clean_text(args.get("q"))
    if q:
        like = "%" + "%".join(q.split()) + "%"
        sql += (f" AND (t.fms_name LIKE '{like}' OR t.problem LIKE '{like}' OR t.solution LIKE '{like}' "
                f"OR t.checklist_requirement LIKE '{like}')")
    if status == "open":
        sql += (" AND COALESCE(TRIM(t.decision),'') = '' AND COALESCE(TRIM(t.status),'') "
                "NOT IN ('Completed','Rejected')")
    elif status == "closed":
        sql += (" AND (COALESCE(TRIM(t.decision),'') <> '' OR COALESCE(TRIM(t.status),'') "
                "IN ('Completed','Rejected'))")
    rows = tasks._q(sql + " ORDER BY t.task_id DESC", database="process_change_request_form", limit=40)
    out = {"requests": [_view(r) for r in rows], "portal": f"{config.INTRASITE_URL}/dashboard_process_change"}
    if len(rows) == 40:
        out["note"] = "Latest 40 shown; narrow with q or status."
    return out


_KEY = re.compile(r"^[a-z0-9_]{3,80}$")


def _fms_keys(text):
    t = str(text or "").strip()
    if _KEY.match(t):
        return [t]
    keys = _links().guess_fms_keys(t)
    if keys:
        return keys
    words = _clean_text(t).split()
    if not words:
        raise tasks.ScopeError("Name the FMS (its key or title).")
    like = "%" + "%".join(words) + "%"
    rows = tasks._q(f"SELECT fms_key FROM alcovedb_2024.fms_definition WHERE title LIKE '{like}' "
                    f"OR fms_key LIKE '{like}'", limit=5)
    return [r["fms_key"] for r in rows if _KEY.match(str(r.get("fms_key") or ""))]


def _for_fms(scope, args):
    keys = _fms_keys(args.get("fms"))
    if not keys:
        raise tasks.ScopeError(f"No FMS matches '{args.get('fms')}'.")
    if len(keys) > 1:
        return {"which_fms": keys, "note": "Several FMS match; ask which one."}
    key = keys[0]
    # process_change_links._rows: is_view = 1 AND FIND_IN_SET(key, fms_keys without spaces),
    # newest first. The MCP server bans the word REPLACE, so the exact
    # FIND_IN_SET match is done here on a LIKE pre-filter.
    rows = tasks._q(_SELECT + f" AND t.fms_keys LIKE '%{key}%' ORDER BY t.created_at DESC, t.task_id DESC",
                    database="process_change_request_form", limit=200)
    rows = [r for r in rows if key in [k.strip() for k in str(r.get("fms_keys") or "").split(",")]][:60]
    return {"fms_key": key, "count": len(rows), "requests": [_view(r) for r in rows]}


def _load_visible(scope, task_id):
    try:
        tid = int(str(task_id).strip().lstrip("#"))
    except (TypeError, ValueError):
        raise tasks.ScopeError("Give the Process Change number, e.g. 1063.")
    rows = tasks._q(_SELECT + f" AND t.task_id = {tid}", database="process_change_request_form", limit=1)
    if not rows:
        raise tasks.ScopeError(f"No Process Change #{tid}.")
    r = rows[0]
    # visible: the dashboard rule, or an FMS request tagged to an FMS (shown on
    # that FMS's dashboard to everyone, process_changes_for)
    if not (_sees_all(scope) or str(r.get("fms_keys") or "").strip()):
        mine = _mine(scope)
        if str(r.get("submit_emp_id") or "").strip().upper() not in mine and \
                str(r.get("reporting_director_emp_id") or "").strip().upper() not in _acting_for(mine):
            raise tasks.ScopeError(f"Process Change #{tid} is not yours or one you decide.")
    return r


def _pdf(r):
    import pdf_report
    v = _view(r, full=True)
    rows = [[k.replace("_", " ").title(), str(v.get(k) or "")] for k in
            ("type", "about", "raised_by", "department", "project", "on", "reporting_director", "status", "decision",
             "decision_remark")
            if v.get(k)]
    secs = [{"heading": "Request", "table": {"columns": ["Field", "Value"], "rows": rows}}]
    if r.get("problem"):
        secs.append({"heading": "Problem", "text": r["problem"]})
    if r.get("solution"):
        secs.append({"heading": "Proposed solution", "text": r["solution"]})
    return pdf_report.build(f"Process Change #{r['task_id']}", "Process Change Request - " + (r.get("specialization") or ""),
                            secs)


def _get(scope, args, state):
    r = _load_visible(scope, args.get("task_id"))
    out = _view(r, full=True)
    send = (args.get("send") or "none").lower()
    if send in ("pdf", "both") and len(state["files"]) < 5:
        state["files"].append((_pdf(r), f"process_change_{r['task_id']}.pdf", "application/pdf"))
        out["pdf"] = "attached"
    if send in ("files", "both"):
        import attachments
        sent, failed = [], []
        for col, label in _FILE_COLS:
            v = str(r.get(col) or "").strip()
            if not v or len(state["files"]) >= 5:
                continue
            if v.lower().startswith("http"):
                out.setdefault("links", []).append(f"{label}: {v}")
                continue
            try:     # the portal links /static/fms_uploads/<name> (process_change_links._rows)
                data, name, mime = attachments.fetch("intrasite", "fms_uploads/" + v.rsplit("/", 1)[-1])
                state["files"].append((data, name, mime))
                sent.append(label)
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{label}: {str(exc)[:80]}")
        out["attached"] = sent or "none"
        if failed:
            out["not_found"] = failed
    return out


# ── raise (FMS kind), create_task_process_change (APP.py:22047) ───────────
PC_ALL_PROJECTS = "ALL PROJECTS"        # APP.py PC_ALL_PROJECTS


def _project_options():
    """The form's Project list (APP.py _pc_project_options): ALL PROJECTS, then
    the visible FMS projects in their sort order. Required since 17-Dec-2026."""
    rows = tasks._q("SELECT project_name FROM alcovedb_2024.fms_project WHERE is_view = 1 "
                    "ORDER BY sort, project_name", limit=200)
    names = [str(r.get("project_name") or "").strip() for r in rows]
    return [PC_ALL_PROJECTS] + [n for n in names if n and n != PC_ALL_PROJECTS]


def _pick_project(text):
    opts = _project_options()
    want = re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()
    if not want:
        raise tasks.ScopeError("Which project is this for? Choose one: " + "; ".join(opts))
    norm = {o: re.sub(r"[^a-z0-9]+", " ", o.lower()).strip() for o in opts}
    exact = [o for o, n in norm.items() if n == want]
    if exact:
        return exact[0]
    near = [o for o, n in norm.items() if all(w in n.split() for w in want.split())]
    if len(near) == 1:
        return near[0]
    raise tasks.ScopeError(("More than one project matches" if near else "Unknown project")
                           + ". Choose one: " + "; ".join(near or opts))


def _prepare_raise(scope, phone, args):
    import actions
    me = scope.me["emp_code"]
    fms_name = str(args.get("fms_name") or "").strip()[:255]
    problem = str(args.get("problem") or "").strip()
    solution = str(args.get("solution") or "").strip()
    if not fms_name or not problem or not solution:     # the form's FMS checks (process_change_dashboard.html:1299)
        raise tasks.ScopeError("FMS name, problem statement and proposed solution are all required.")
    project = _pick_project(args.get("project"))
    m = actions._media(phone)
    if not m:
        raise tasks.ScopeError("The form needs a supporting document: send it on WhatsApp first, then ask again.")
    who = str(args.get("employee") or "").strip()
    emp = actions.find_one(who, None) if who else {"code": me}
    subj = tasks._q("SELECT Department, Reporting_DOER_id, alcovedb_2024.emp_name(Reporting_DOER_id) AS director, "
                    f"Person_Accountable AS name FROM alcovedb_2024.employee_master WHERE Emp_Code = '{tasks._code(emp['code'])}' "
                    "AND STATUS = 'ACTIVE' LIMIT 1", limit=1)
    if not subj:
        raise tasks.ScopeError(f"{emp['code']} is not an ACTIVE employee.")
    s = subj[0]
    keys = _links().guess_fms_keys(fms_name, problem)
    summary = "\n".join([
        "New Process Change request (FMS)",
        f"Employee: {s.get('name')} ({emp['code']}), {s.get('Department') or '-'}",
        f"Reporting director: {s.get('director') or '-'}",
        f"Project: {project}",
        f"FMS name: {fms_name}" + (f"  [tagged: {', '.join(keys)}]" if keys else ""),
        f"Problem: {problem}", f"Proposed solution: {solution}",
        f"Supporting document: {m.get('name')} (the file you sent)"])
    return features.propose(phone, NAME, "raise", {"emp": emp["code"], "fms_name": fms_name, "project": project, "problem": problem,
                                                   "solution": solution, "media_at": m.get("at")}, summary, me)


def _secure_filename(name):
    name = re.sub(r"[^A-Za-z0-9_.-]", "", re.sub(r"\s+", "_", str(name or "")))   # werkzeug-style
    return name.strip("._")[:120] or "document"


def _raise(p, actor, phone):
    import actions
    import attachments
    import whatsapp
    import writes
    m = actions._media(phone)
    if not m or m.get("at") != p.get("media_at"):
        raise writes.WriteError("The file you sent has expired or changed; send it again and ask again.")
    data, mime = whatsapp.download_media(m["msg"])
    # The portal saves secure_filename(name) into static/fms_uploads (S3-managed);
    # a time prefix keeps a same-named file from being overwritten.
    fname = f"{tasks.now():%Y%m%d%H%M%S}_{_secure_filename(m.get('name'))}"
    s3, cfg = attachments._client("intrasite")
    prefix = (cfg.get("prefix") or "").strip("/")
    s3.put_object(Bucket=cfg["bucket"], Key=(prefix + "/" if prefix else "") + "static/fms_uploads/" + fname,
                  Body=data, ContentType=mime or "application/octet-stream")
    with writes.tx() as cur:
        cur.execute("SELECT Department, TRIM(Reporting_DOER_id) AS director FROM alcovedb_2024.employee_master "
                    "WHERE Emp_Code = %s AND STATUS = 'ACTIVE' LIMIT 1", (p["emp"],))
        s = cur.fetchone()
        if not s:
            raise writes.WriteError(f"{p['emp']} is no longer an ACTIVE employee.")
        project = p.get("project") or ""
        if project not in _project_options():     # the form's check (APP.py create_task_process_change)
            raise writes.WriteError("Choose the Project again: it is no longer in the list.")
        # same columns and values as the portal's INSERT for an FMS request
        cur.execute(f"""INSERT INTO {TABLE} (submit_emp_id, department, reporting_director_emp_id, specialization,
                        submitted_by, fms_name, problem, solution, fms_file, created_at, project)
                        VALUES (%s,%s,%s,'FMS',%s,%s,%s,%s,%s,%s,%s)""",
                    (actor, (s.get("Department") or "").strip(), (s.get("director") or "").strip(), actor,
                     p["fms_name"], p["problem"], p["solution"], fname, tasks.now().replace(microsecond=0),
                     project))
        new_id = cur.lastrowid
        _links().tag_new_request(cur, new_id, p["fms_name"], p["problem"])   # process_change_links.py
    # no mail on submit (APP.py:22150: "only after complete")
    return (f"Process Change #{new_id} raised (FMS: {p['fms_name']}). It waits for the reporting director's "
            f"decision: {config.INTRASITE_URL}/dashboard_process_change")


ACTIONS = {"raise": _raise}


def run(scope, phone, name, args, state):
    if name == "process_change_list":
        return _list(scope, args)
    if name == "process_changes_for":
        return _for_fms(scope, args)
    if name == "process_change_get":
        return _get(scope, args, state)
    if name == "prepare_process_change_raise":
        return _prepare_raise(scope, phone, args)
    raise tasks.ScopeError("Unknown Process Change tool.")


TOOLS = [
    {"name": "process_change_list", "who": "all",
     "description": "Process Change requests the asker may see: box mine (raised by them, default), to_decide "
                    "(open ones where they are the reporting director or the director's EA), all (everything "
                    "they may see). status open / closed / any; q = words in FMS name / problem.",
     "input_schema": {"type": "object", "properties": {
         "box": {"type": "string", "enum": ["mine", "to_decide", "all"]},
         "status": {"type": "string", "enum": ["open", "closed", "any"]}, "q": {"type": "string"}},
         "additionalProperties": False}},
    {"name": "process_changes_for", "who": "all",
     "description": "All Process Change requests about one FMS (as its dashboard's 'Process Changes' button "
                    "lists them). fms = the FMS key or its name.",
     "input_schema": {"type": "object", "properties": {"fms": {"type": "string"}},
                      "required": ["fms"], "additionalProperties": False}},
    {"name": "process_change_get", "who": "all",
     "description": "One Process Change request by number: details; send=pdf (a summary PDF), files (its "
                    "attachments), both, or none.",
     "input_schema": {"type": "object", "properties": {
         "task_id": {"type": "integer"}, "send": {"type": "string", "enum": ["none", "pdf", "files", "both"]}},
         "required": ["task_id"], "additionalProperties": False}},
    {"name": "prepare_process_change_raise", "who": "all",
     "description": "Raise an FMS Process Change request with the asker's last WhatsApp file as the supporting "
                    "document. employee = whose process (default the asker; sets the reporting director). "
                    "project = the Project it is for (required, as on the form: ALL PROJECTS or one FMS "
                    "project, e.g. NEW KOLKATA - SANGAM); ask if the asker did not say. Asker confirms.",
     "input_schema": {"type": "object", "properties": {
         "fms_name": {"type": "string"}, "problem": {"type": "string"}, "solution": {"type": "string"},
         "project": {"type": "string"}, "employee": {"type": "string"}},
         "required": ["fms_name", "problem", "solution", "project"], "additionalProperties": False}},
]
JOBS = []
