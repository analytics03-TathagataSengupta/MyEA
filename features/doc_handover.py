"""
Document Handover (portal: FMS - DOCUMENTS HANDED OVER).

The old /dochandover/... routes in New Intrasite V2/APP.py:46181-46229 are now
only redirects: since 02-Nov-2026 the module runs on the FMS Engine as
fms_key 'documents_handed_over', schema dochandover
(sql/fms_engine/10_documents_handed_over_definition.sql):

  raise  anyone signed in (raise_open = 1). Form: Type Of Documents (Original /
         Certified Copy / E-Copy / Photocopy, required), Details (required),
         Project (optional, fms_project list), Name of Sender / Receiver
         (optional employee pickers), scanned copy REQUIRED
         (tracker_config.raise_attachment_required). Task name
         'Doc Handover: {doc_type}'. START -> P2.
  P2     GIVE ACCEPTANCE, House Manager AR001177: Yes = accept (-> STOP,
         Completed); No = return to the submitter (remark required) -> P1.
  P1     RESUBMIT RETURNED DOCUMENT, the raiser: Yes -> P2.

So accept / return / resubmit / submit are the engine's own fms_submit /
fms_raise, run in-process exactly like the bot's core FMS actions
(actions._exec_fms_submit / _exec_fms_raise: the engine re-checks the
submitter and the stage under a row lock inside its own transaction).
Who may act: the engine's fms_submitters (fms_engine.py:6117), plus the
full-access list (the owner's standing rule for every FMS step, as in
actions._submit_check). Who may see: the engine's dashboard 'involved' scope
(fms_engine.py:5934 _list_tasks: doer / pool / raiser / HOD of the doer) and
task page (fms_engine.py:7246: doer / pool / raiser / fms_can_view_all), plus
full access.
"""

import actions
import features
import tasks

NAME = "doc_handover"
FMS_KEY = "documents_handed_over"
DB = "dochandover"
PROMPT = ("- Document Handover: doc_handover_list / doc_handover_status to read; to accept, return (with a "
          "reason) or resubmit a handover use the doc_handover_prepare_* tools; a new handover needs the "
          "scanned copy sent on WhatsApp first (doc_handover_prepare_submit).")

# fms_engine.py:130 DONE_STATUSES
DONE = ("Completed", "Cancelled", "Done", "Returned", "Canceled", "Stopped")
DOC_TYPES = ("Original", "Certified Copy", "E-Copy", "Photocopy")
STEP_TITLE = {"P2": "waiting for acceptance (House Manager)",
              "P1": "returned to the submitter for resubmission",
              "STOP": "accepted (closed)"}

_ID = {"type": "integer", "description": "Handover task id (doc_handover_list)."}
TOOLS = [
    {"name": "doc_handover_list",
     "description": "Open document handovers: box 'to_accept' (waiting for my acceptance), 'returned' "
                    "(returned to me to resubmit), 'sent' (submitted by me, still open), 'mine' (all of "
                    "these, plus my team's: default) or 'everything' (all open ones; only for those the "
                    "portal lets see every handover).",
     "input_schema": {"type": "object", "properties": {
         "box": {"type": "string", "enum": ["mine", "to_accept", "returned", "sent", "everything"]}},
         "additionalProperties": False}},
    {"name": "doc_handover_status",
     "description": "One document handover: type, details, sender / receiver, where it is, due time and "
                    "its history (accepted / returned with the reason).",
     "input_schema": {"type": "object", "properties": {"task_id": _ID},
                      "required": ["task_id"], "additionalProperties": False}},
    {"name": "doc_handover_prepare_accept",
     "description": "Propose accepting a handover waiting at P2 (the House Manager's step). Asker must say YES.",
     "input_schema": {"type": "object", "properties": {"task_id": _ID, "remark": {"type": "string"}},
                      "required": ["task_id"], "additionalProperties": False}},
    {"name": "doc_handover_prepare_return",
     "description": "Propose returning a handover at P2 to its submitter; a reason (remark) is required. "
                    "Asker must say YES.",
     "input_schema": {"type": "object", "properties": {"task_id": _ID, "remark": {"type": "string"}},
                      "required": ["task_id", "remark"], "additionalProperties": False}},
    {"name": "doc_handover_prepare_resubmit",
     "description": "Propose resubmitting a handover that was returned to the asker (P1) back for acceptance. "
                    "attach_last_file=true attaches the file they last sent on WhatsApp. Asker must say YES.",
     "input_schema": {"type": "object", "properties": {
         "task_id": _ID, "remark": {"type": "string"}, "attach_last_file": {"type": "boolean"}},
         "required": ["task_id"], "additionalProperties": False}},
    {"name": "doc_handover_prepare_submit",
     "description": "Propose a NEW document handover. The scanned copy is required: the asker must have "
                    "sent it on WhatsApp just before. doc_type: Original, Certified Copy, E-Copy or Photocopy. "
                    "sender / receiver: employee name or code (optional). project: optional, a listed project.",
     "input_schema": {"type": "object", "properties": {
         "doc_type": {"type": "string", "enum": list(DOC_TYPES)},
         "details": {"type": "string", "description": "What the documents are."},
         "sender": {"type": "string"}, "receiver": {"type": "string"},
         "project": {"type": "string"}, "remark": {"type": "string"}},
         "required": ["doc_type", "details"], "additionalProperties": False}},
]


def _mine(scope):
    return sorted({scope.me["emp_code"], *scope.me.get("aliases", [])})


def _pool_any(codes, col="t.emp_code"):
    # = FIND_IN_SET(code, REPLACE(UPPER(pool), ' ', '')) of _list_tasks, written
    # without REPLACE (the MCP read path refuses that keyword).
    return " OR ".join(f"UPPER(COALESCE({col}, '')) REGEXP '(^|,)[[:space:]]*{c}[[:space:]]*(,|$)'"
                       for c in codes)


def view_all(scope):
    """fms_can_view_all (fms_engine.py:2971): engine admins / designers
    (fms_access) and this FMS's viewers / super users
    (fms_definition_access); plus the bot's full-access list."""
    if scope.all_access:
        return True
    lst = tasks._in_list(_mine(scope))
    rows = tasks._q(
        "SELECT 1 AS ok FROM alcovedb_2024.fms_access WHERE is_view = 1 "
        f"AND UPPER(TRIM(emp_code)) IN ({lst}) AND role IN ('admin','designer') "
        "UNION ALL SELECT 1 FROM alcovedb_2024.fms_definition_access a "
        "JOIN alcovedb_2024.fms_definition d ON d.fms_id = a.fms_id "
        f"WHERE a.is_view = 1 AND d.fms_key = '{FMS_KEY}' AND UPPER(TRIM(a.emp_code)) IN ({lst}) "
        "AND a.role IN ('viewer','superuser')", limit=1)
    return bool(rows)


_COLS = ("t.task_id, t.task_name, t.task_details, t.project, TRIM(t.current_stage) AS stage, t.status, "
         "t.planned_end_time AS due, t.created_at, alcovedb_2024.emp_name(t.actual_emp_code) AS doer, "
         "COALESCE(alcovedb_2024.emp_name(t.created_emp_code), t.created_emp_code) AS submitted_by")
_OPEN = ("t.is_view = 1 AND COALESCE(t.status, '') NOT IN (" + ",".join(f"'{s}'" for s in DONE) + ") "
         "AND TRIM(t.current_stage) <> 'STOP'")


def _row(r):
    out = {k: (str(v) if k in ("due", "created_at") and v is not None else v) for k, v in r.items()
           if v not in (None, "")}
    out["where"] = STEP_TITLE.get(r.get("stage"), r.get("stage"))
    return out


def list_handovers(scope, box="mine"):
    codes = _mine(scope)
    lst = tasks._in_list(codes)
    doer = f"(UPPER(TRIM(t.actual_emp_code)) IN ({lst}) OR {_pool_any(codes)})"
    raiser = f"UPPER(TRIM(t.created_emp_code)) IN ({lst})"
    hod = f"UPPER(TRIM(COALESCE(alcovedb_2024.emp_hod(t.actual_emp_code), ''))) IN ({lst})"
    box = (box or "mine").lower()
    cond = {"to_accept": f"TRIM(t.current_stage) = 'P2' AND {doer}",
            "returned": f"TRIM(t.current_stage) = 'P1' AND {doer}",
            "sent": raiser,
            "mine": f"({doer} OR {raiser} OR {hod})"}.get(box)
    if box == "everything":
        if not view_all(scope):
            raise tasks.ScopeError("Only the Document Handover admins / viewers see every handover; "
                                   "ask for 'mine', 'to_accept', 'returned' or 'sent'.")
        cond = "1=1"
    if cond is None:
        raise tasks.ScopeError("box must be mine, to_accept, returned, sent or everything.")
    rows = tasks._q(f"SELECT {_COLS} FROM dochandover.tasks t WHERE {_OPEN} AND {cond} "
                    "ORDER BY t.task_id DESC LIMIT 60", database=DB, limit=60)
    return {"box": box, "count": len(rows), "handovers": [_row(r) for r in rows],
            **({"note": "Showing the latest 60."} if len(rows) == 60 else {})}


def status(scope, task_id):
    tid = int(task_id)
    rows = tasks._q(f"SELECT {_COLS}, t.actual_emp_code, t.emp_code AS pool, t.created_emp_code, t.is_view, "
                    "t.remark FROM dochandover.tasks t WHERE t.task_id = " + str(tid), database=DB, limit=1)
    if not rows:
        raise tasks.ScopeError(f"No document handover #{tid}.")
    r = rows[0]
    codes = set(_mine(scope))
    involved = ({str(r.get("actual_emp_code") or "").strip().upper(),
                 str(r.get("created_emp_code") or "").strip().upper()}
                | {c.strip().upper() for c in str(r.get("pool") or "").split(",")})
    if not (codes & involved) and not view_all(scope):
        raise tasks.ScopeError(f"Handover #{tid} is not yours to see (you are not its submitter or doer).")
    vals = tasks._q("SELECT field_key, value FROM alcovedb_2024.fms_task_value "
                    f"WHERE task_db = '{DB}' AND task_id = {tid} AND is_view = 1 "
                    "AND field_key IN ('sender','receiver','doc_type') ORDER BY id", limit=20)
    v = {x["field_key"]: x["value"] for x in vals}
    names = tasks.names_for([c for c in (v.get("sender"), v.get("receiver"))
                             if c and tasks._CODE_RE.match(str(c).strip().upper())])
    hist = tasks._q("SELECT from_stage, to_stage, decision, remark, actual_time, "
                    "COALESCE(alcovedb_2024.emp_name(submit_id), '') AS by_name FROM dochandover.task_updates "
                    f"WHERE task_id = {tid} ORDER BY update_id", database=DB, limit=40)
    out = _row({k: r.get(k) for k in ("task_id", "task_name", "task_details", "project", "stage", "status",
                                      "due", "created_at", "doer", "submitted_by")})
    if str(r.get("is_view")) == "0":
        out["hidden"] = "cancelled / removed on the portal"
    for k in ("sender", "receiver"):
        if v.get(k):
            out[k] = names.get(str(v[k]).strip().upper(), v[k])
    if v.get("doc_type"):
        out["doc_type"] = v["doc_type"]
    out["history"] = [{"from": h.get("from_stage"), "to": h.get("to_stage"), "decision": h.get("decision"),
                       "remark": h.get("remark"), "at": str(h.get("actual_time") or ""),
                       "by": h.get("by_name") or None} for h in hist]
    return out


# ── engine access (one place, so tests can stand in for it) ─────────────────
def _engine_step(scope, task_id):
    """(defn title, task dict, override) for the open task, after the
    engine's own submitter check (actions._submit_check)."""
    import writes
    with writes.engine_ctx(scope.me["emp_code"]) as e:
        defn, task = actions._load_task(e, DB, int(task_id))
        if defn.get("fms_key") != FMS_KEY:
            raise tasks.ScopeError(f"#{task_id} is not a document handover.")
        if str(task.get("status") or "") in e.fms_done_statuses(defn):
            raise tasks.ScopeError(f"Handover #{task_id} is already closed ({task.get('status')}).")
        override = actions._submit_check(e, scope, defn, task)
        return defn["title"], task, override


def _engine_raise_check(scope, values, project):
    """Runs the engine's own raise validation (raise_open, required fields,
    employee / project values) without writing. Returns the FMS title."""
    import writes
    actor = scope.me["emp_code"]
    with writes.engine_ctx(actor) as e:
        defn = e.fms_def(FMS_KEY)
        if not defn:
            raise tasks.ScopeError("Document Handover is not available right now.")
        if not e.fms_can_raise(defn, actor):
            raise tasks.ScopeError("You are not allowed to raise a document handover.")
        fields, _fixed, _projects = actions._raise_form(e, defn, actor)
        errs = e.fms_validate_values(fields, {**values, **({"project": project} if project else {})},
                                     {"attachment": "pending-upload"}, e.fms_project_rows())
        if errs:
            raise tasks.ScopeError("Missing or invalid: " + "; ".join(map(str, errs)))
        return defn["title"]


# step -> decision label (sql/fms_engine/10_documents_handed_over_definition.sql decisions)
_VERB = {"accept": ("P2", "Yes"), "return": ("P2", "No"), "resubmit": ("P1", "Yes")}


def prepare_decision(scope, phone, verb, task_id, remark="", attach=False):
    stage, decision = _VERB[verb]
    remark = (remark or "").strip()
    if verb == "return" and not remark:
        raise tasks.ScopeError("Give the reason for returning it (remark).")
    if attach and not actions._media(phone):
        raise tasks.ScopeError("Send the file on WhatsApp first, then ask again.")
    title, task, override = _engine_step(scope, task_id)
    at = str(task.get("current_stage") or "").strip()
    if at != stage:
        raise tasks.ScopeError(f"Handover #{task_id} is at {at} ({STEP_TITLE.get(at, at)}), so it cannot be "
                               f"{'accepted' if verb == 'accept' else verb + 'ed'} now.")
    params = {"fms_key": FMS_KEY, "task_db": DB, "task_id": int(task_id), "stage": stage,
              "decision": decision, "remark": remark, "values": {}, "attach": bool(attach),
              "override": bool(override)}
    what = {"accept": "Accept", "return": "Return to the submitter", "resubmit": "Resubmit for acceptance"}[verb]
    lines = [f"{what}: document handover *#{task_id}*", f"• {task.get('task_name') or ''}".rstrip()]
    details = task.get("task_details") or (task.get("raw") or {}).get("task_details")
    if details:
        lines.append(f"• Details: {str(details)[:200]}")
    if remark:
        lines.append(f"• {'Reason' if verb == 'return' else 'Remark'}: {remark}")
    if attach:
        lines.append(f"• Attachment: {actions._media(phone).get('name') or 'the file you sent'}")
    if override:
        lines.append("• (you act with full access; the step's doer is someone else)")
    return features.propose(phone, NAME, "decide", params, "\n".join(lines), scope.me["emp_code"])


def _person_code(who):
    if not (who or "").strip():
        return ""
    return actions.find_one(who)["code"]       # any active employee, like the form's picker


def prepare_submit(scope, phone, args):
    doc_type = (args.get("doc_type") or "").strip()
    match = next((d for d in DOC_TYPES if d.lower() == doc_type.lower()), None)
    if not match:
        raise tasks.ScopeError("Type of documents must be one of: " + ", ".join(DOC_TYPES) + ".")
    details = (args.get("details") or "").strip()
    if not details:
        raise tasks.ScopeError("Describe the documents (details).")
    m = actions._media(phone)
    if not m:
        raise tasks.ScopeError("The scanned copy is required: send it on WhatsApp first, then ask again.")
    values = {"doc_type": match, "details": details}
    names = {}
    for k in ("sender", "receiver"):
        code = _person_code(args.get(k))
        if code:
            values[k] = code
            names[k] = (actions.employee(code) or {}).get("name") or code
    project = (args.get("project") or "").strip()
    title = _engine_raise_check(scope, values, project)
    if project:
        values["project"] = project
    params = {"fms_key": FMS_KEY, "task_name": f"Doc Handover: {match}", "project": "",
              "values": values, "remark": (args.get("remark") or "").strip(), "attach": True}
    lines = [f"New *{title}*", f"• Type: {match}", f"• Details: {details[:300]}"]
    lines += [f"• {k.title()}: {names[k]}" for k in ("sender", "receiver") if k in names]
    if project:
        lines.append(f"• Project: {project}")
    if params["remark"]:
        lines.append(f"• Remark: {params['remark']}")
    lines.append(f"• Scanned copy: {m.get('name') or 'the file you sent'}")
    lines.append("• Goes to the House Manager for acceptance")
    return features.propose(phone, NAME, "raise", params, "\n".join(lines), scope.me["emp_code"])


def run(scope, phone, name, args, state):
    if name == "doc_handover_list":
        return list_handovers(scope, args.get("box") or "mine")
    if name == "doc_handover_status":
        return status(scope, args["task_id"])
    if name == "doc_handover_prepare_accept":
        return prepare_decision(scope, phone, "accept", args["task_id"], args.get("remark", ""))
    if name == "doc_handover_prepare_return":
        return prepare_decision(scope, phone, "return", args["task_id"], args.get("remark", ""))
    if name == "doc_handover_prepare_resubmit":
        return prepare_decision(scope, phone, "resubmit", args["task_id"], args.get("remark", ""),
                                bool(args.get("attach_last_file")))
    if name == "doc_handover_prepare_submit":
        return prepare_submit(scope, phone, args)
    raise tasks.ScopeError("Unknown tool.")


def _decide(params, actor, phone):
    # fms_engine.fms_submit re-checks the submitter (fms_submitters) and the
    # stage (expected_stage) under FOR UPDATE inside its transaction.
    if params.get("fms_key") != FMS_KEY or params.get("task_db") != DB:
        return "Not saved: that is not a document handover."
    return actions._exec_fms_submit(params, actor, phone)


def _raise(params, actor, phone):
    if params.get("fms_key") != FMS_KEY:
        return "Not saved: that is not a document handover."
    return actions._exec_fms_raise(params, actor, phone)


ACTIONS = {"decide": _decide, "raise": _raise}
JOBS = []
