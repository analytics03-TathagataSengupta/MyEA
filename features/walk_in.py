"""
Walk-ins and site visits (New Intrasite V2: FMS - SALES DIRECT CLIENT
WALK/CHANNEL PARTNER VISIT and FMS - SALES (PLANNED CLIENT SITE VISIT)).

How the portal runs them (read 11-Dec-2026):
  * Direct walk-in = FMS Engine definition direct_client_walk_in_fms
    (fms_id 24, task_db fms_direct_client_walk_in_main). A walk-in is created
    ONLY by an INSERT into fms_direct_client_walk_in_task.visitor_registrations
    (salesforce_fms_api.py:743 _direct_walk_in, INSERT at :775); the trigger
    trg_visitor_registration_to_fms (sql/fms_engine/11_direct_client_walk_in_merge.sql:116)
    then writes DCWI-<id> at P1A and P1B with rotation-picked executives and
    task_executive_map. The definition refuses a manual raise
    (fms_definition.raise_modes = 'api', tracker_config.raise_when =
    [{"raiser_in": ["SYSTEM"]}], "Walk-ins are raised by the visitor
    registration (Salesforce).") -- so no employee role registers walk-ins in
    the portal. The bot's register tool is therefore OFF unless
    WALK_IN_REGISTER=1, and then only for the definition's superusers
    (fms_definition_access role 'superuser' of fms 24): see _may_register.
  * Planned site visit = sales_planned_site_visit_fms (fms_id 12), raised by
    Salesforce (/api/sf/planned-walk-in) or the engine's own raise form
    (raise_modes 'form,api'): the core bot's FMS raise tools already cover that
    (fms_raisable / prepare_fms_raise), so nothing is duplicated here.
  * Retired: /sync_site_visit_sheet and /api/create_site_visit_task
    (APP.py:46307-46323, "planned site visits come from Salesforce").
  * Who sees which task: the engine dashboard (fms_engine.py:6270
    _visible_scope, :2975 fms_can_view_all, :5964 _list_tasks 'involved'):
    FMS admins / designers (fms_access) and the definition's viewers /
    superusers see all; anyone else the tasks where they are the doer, in the
    pool (emp_code list), the raiser, or the doer's HOD. Beside each walk-in
    task the portal shows the visitor panel (sales_walk_in_visitor.py:38
    panel: name, contact, email, tower, flat, project, reference, visit time,
    handled by) to whoever may see the task; the bot shows the same minus the
    e-mail.
"""

import os
import re
import time
from datetime import datetime, timedelta

import features
import tasks

NAME = "walk_in"
PROMPT = ("- Walk-ins / site visits: walk_in_list for the asker's walk-ins and planned site visits "
          "(today, pending or a date). Planned site visits are booked with the FMS raise tools "
          "(sales_planned_site_visit_fms); walk_in_register only when that tool is offered.")

WALK_IN_KEY = "direct_client_walk_in_fms"          # fms_id 24
PLANNED_KEY = "sales_planned_site_visit_fms"       # fms_id 12
WALK_DB = "fms_direct_client_walk_in_main"
VISITOR_TABLE = "fms_direct_client_walk_in_task.visitor_registrations"
PLANNED_DB = "sales_planned_site_visit_fms"
# fms_engine.py:130 DONE_STATUSES (a 'pending' list leaves these out)
DONE = ("Completed", "Cancelled", "Done", "Returned", "Canceled", "Stopped")
_DONE_SQL = ",".join(f"'{s}'" for s in DONE)
MAX_ROWS = 60
# salesforce_fms_api.py:724 _VISITOR_TEXT, the text columns the API takes
TEXT_FIELDS = ("site", "form_type", "visitor_type", "visitor_category", "name", "contact_number",
               "email", "address", "reference", "sub_reference", "site_visit_reference",
               "appointment_person_name", "handle_person_name", "organisation_name",
               "project_name", "tower_number", "flat_number", "purpose_of_visit",
               "select_project", "feedback")


def _register_on():
    return os.environ.get("WALK_IN_REGISTER", "").strip() == "1"


def _my_codes(scope):
    return sorted({scope.me["emp_code"], *(scope.me.get("aliases") or [])})


# ── who is in the walk-in / site-visit flows (decides only whether the list
#    tool is offered; run() applies the portal's exact per-task rule) ───────
_PEOPLE = {"at": 0.0, "codes": set()}


def _flow_people():
    if time.time() - _PEOPLE["at"] < 600:
        return _PEOPLE["codes"]
    rows = tasks._q(
        "SELECT UPPER(TRIM(emp_code)) AS c FROM fms_direct_client_walk_in_task.rotation_pool "
        "UNION SELECT UPPER(TRIM(hod_emp_code)) FROM fms_direct_client_walk_in_task.rotation_pool "
        "UNION SELECT UPPER(TRIM(emp_code)) FROM alcovedb_2024.fms_access WHERE is_view = 1 "
        "UNION SELECT UPPER(TRIM(a.emp_code)) FROM alcovedb_2024.fms_definition_access a "
        "JOIN alcovedb_2024.fms_definition d ON d.fms_id = a.fms_id "
        f"WHERE d.fms_key IN ('{WALK_IN_KEY}','{PLANNED_KEY}') AND a.is_view = 1 "
        f"UNION SELECT UPPER(TRIM(actual_emp_code)) FROM {WALK_DB}.tasks "
        f"WHERE is_view = 1 AND status NOT IN ({_DONE_SQL}) "
        f"UNION SELECT UPPER(TRIM(alcovedb_2024.emp_hod(actual_emp_code))) FROM {WALK_DB}.tasks "
        f"WHERE is_view = 1 AND status NOT IN ({_DONE_SQL}) "
        f"UNION SELECT UPPER(TRIM(actual_emp_id)) FROM {PLANNED_DB}.tasks "
        f"WHERE is_view = 1 AND status NOT IN ({_DONE_SQL}) "
        f"UNION SELECT UPPER(TRIM(alcovedb_2024.emp_hod(actual_emp_id))) FROM {PLANNED_DB}.tasks "
        f"WHERE is_view = 1 AND status NOT IN ({_DONE_SQL})",
        database="alcovedb_2024", limit=3000)
    _PEOPLE["codes"] = {str(r.get("c") or "").strip().upper() for r in rows if r.get("c")}
    _PEOPLE["at"] = time.time()
    return _PEOPLE["codes"]


def _in_flows(scope):
    return bool(set(_my_codes(scope)) & _flow_people())


def _view_all(codes, fms_key):
    """fms_engine.py:2975 fms_can_view_all: FMS admin / designer, or this
    definition's viewer / superuser."""
    lst = tasks._in_list(codes)
    rows = tasks._q(
        "SELECT 1 AS ok FROM alcovedb_2024.fms_access WHERE is_view = 1 "
        f"AND role IN ('admin','designer') AND UPPER(TRIM(emp_code)) IN ({lst}) "
        "UNION SELECT 1 FROM alcovedb_2024.fms_definition_access a "
        "JOIN alcovedb_2024.fms_definition d ON d.fms_id = a.fms_id "
        f"WHERE d.fms_key = '{fms_key}' AND a.is_view = 1 AND a.role IN ('viewer','superuser') "
        f"AND UPPER(TRIM(a.emp_code)) IN ({lst})", database="alcovedb_2024", limit=1)
    return bool(rows)


def _involved(codes, doer, pool, created):
    """fms_engine.py:5964 _list_tasks scope 'involved' (no hide_from_doer_hod
    on either definition): doer, pool member, raiser, or the doer's HOD."""
    lst = tasks._in_list(codes)
    # The engine's FIND_IN_SET(code, REPLACE(UPPER(pool), ' ', '')): the MCP
    # server refuses REPLACE, and a fixed-width AR###### code inside the
    # comma list matches the same rows with LIKE.
    pool_c = " OR ".join(f"UPPER(t.`{pool}`) LIKE '%{tasks._code(c)}%'" for c in codes)
    return (f"(UPPER(TRIM(t.`{doer}`)) IN ({lst}) OR {pool_c} "
            f"OR UPPER(TRIM(t.`{created}`)) IN ({lst}) "
            f"OR UPPER(TRIM(COALESCE(alcovedb_2024.emp_hod(t.`{doer}`), ''))) IN ({lst}))")


def _may_register(scope):
    """Off by default (WALK_IN_REGISTER=1 turns it on). The portal lets no
    employee raise a walk-in (raise_when: SYSTEM only); when switched on, only
    the walk-in FMS's superusers -- the people who may already act on any of
    its steps (fms_submitters) -- may register one from the bot."""
    if not _register_on():
        return False
    return _is_superuser(_my_codes(scope))


def _is_superuser(codes):
    lst = tasks._in_list(codes)
    return bool(tasks._q(
        "SELECT 1 AS ok FROM alcovedb_2024.fms_definition_access a "
        "JOIN alcovedb_2024.fms_definition d ON d.fms_id = a.fms_id "
        f"WHERE d.fms_key = '{WALK_IN_KEY}' AND a.is_view = 1 AND a.role = 'superuser' "
        f"AND UPPER(TRIM(a.emp_code)) IN ({lst})", database="alcovedb_2024", limit=1))


_STR = {"type": "string"}
TOOLS = [
    {"name": "walk_in_list", "who": lambda s: bool(s.all_access or _in_flows(s)),
     "description": "The asker's walk-ins (Direct Client Walk-In FMS, with the visitor's name, contact, "
                    "project, tower, reference, handled by) and planned site visits (Planned Client Site "
                    "Visit FMS), as the portal shows them to this person. Use for 'my walk-ins today', "
                    "'site visits today', 'pending walk-in steps'.",
     "input_schema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["both", "walk_in", "planned"], "description": "default both"},
         "when": {"type": "string", "description": "'today' (default), 'pending' (open steps), or a date YYYY-MM-DD"}},
         "additionalProperties": False}},
    {"name": "walk_in_register", "who": _may_register,
     "description": "Register a walk-in visitor (creates the visitor registration; the portal then opens "
                    "DCWI-<id> at P1A/P1B with rotation executives). Needs name and contact number; asks "
                    "YES before saving. Use only when asked to register a walk-in.",
     "input_schema": {"type": "object", "properties": {
         "name": _STR, "contact_number": _STR,
         "site": {"type": "string", "enum": ["NEW KOLKATA", "NEW KOLKATA TRIVENI"], "description": "default NEW KOLKATA"},
         "project_name": {"type": "string", "description": "e.g. NEW KOLKATA SANGAM"},
         "tower_number": _STR, "flat_number": {"type": "string", "description": "unit / configuration of interest"},
         "visitor_type": {"type": "string", "description": "e.g. FRESH VISITOR, RE-VISITOR, EXISTING, OTHER BROKER"},
         "form_type": {"type": "string", "description": "e.g. VISITOR REGISTRATION FORM, Site Visit"},
         "reference": {"type": "string", "description": "source, e.g. Other Broker, Facebook, Word of Mouth"},
         "sub_reference": _STR,
         "organisation_name": {"type": "string", "description": "channel partner / broker firm"},
         "handle_person": {"type": "string", "description": "who handled the visitor: name or code (default: the asker)"},
         "appointment_person": {"type": "string", "description": "who fixed the appointment: name or code"},
         "purpose_of_visit": _STR, "email": _STR,
         "number_of_visitors": {"type": "integer"},
         "visit_time": {"type": "string", "description": "YYYY-MM-DD HH:MM (default now)"}},
         "required": ["name", "contact_number"], "additionalProperties": False}},
]


# ── reads ────────────────────────────────────────────────────────────────
def _day_or(when):
    w = (when or "today").strip().lower()
    if w in ("", "today"):
        return tasks.now().date()
    if w == "pending":
        return None
    if w == "yesterday":
        return tasks.now().date() - timedelta(days=1)
    try:
        return datetime.strptime(w, "%Y-%m-%d").date()
    except ValueError:
        raise tasks.ScopeError("Say 'today', 'pending' or a date as YYYY-MM-DD.")


def _titles(fms_key):
    rows = tasks._q(
        "SELECT s.step_code, s.title FROM alcovedb_2024.fms_step s "
        "JOIN alcovedb_2024.fms_definition d ON d.fms_id = s.fms_id AND s.version = d.current_version "
        f"WHERE d.fms_key = '{fms_key}'", database="alcovedb_2024", limit=80)
    return {str(r.get("step_code") or "").strip(): r.get("title") or "" for r in rows}


def _s(v):
    if v is None:
        return ""
    return v.strftime("%Y-%m-%d %H:%M") if isinstance(v, datetime) else str(v).strip()


def _walk_ins(codes, day, see_all=False):
    vis = "1=1" if see_all or _view_all(codes, WALK_IN_KEY) else _involved(
        codes, "actual_emp_code", "emp_code", "created_emp_code")
    when = (f"t.status NOT IN ({_DONE_SQL})" if day is None
            else f"DATE(vr.`timestamp`) = '{day.isoformat()}'")
    rows = tasks._q(
        "SELECT t.task_id, t.task_name, t.current_stage, t.status, t.planned_end_time, "
        "alcovedb_2024.emp_name(t.actual_emp_code) AS doer, "
        "vr.name AS visitor, vr.contact_number, vr.visitor_type, vr.project_name, vr.tower_number, "
        "vr.flat_number, vr.reference, vr.sub_reference, vr.organisation_name, vr.purpose_of_visit, "
        "vr.`timestamp` AS visit_time, alcovedb_2024.emp_name(vr.handle_person_emp_code) AS handled_by "
        f"FROM {WALK_DB}.tasks t LEFT JOIN {VISITOR_TABLE} vr ON vr.id = t.visitor_reg_id "
        f"WHERE t.is_view = 1 AND {vis} AND {when} ORDER BY t.task_id DESC",
        database=WALK_DB, limit=MAX_ROWS + 1)
    titles = _titles(WALK_IN_KEY)
    out = []
    for r in rows[:MAX_ROWS]:
        st = str(r.get("current_stage") or "").strip()
        out.append({k: v for k, v in {
            "task": r.get("task_name") or r.get("task_id"), "task_id": r.get("task_id"),
            "step": f"{st} {titles.get(st, '')}".strip(), "status": r.get("status"),
            "with": r.get("doer"), "deadline": _s(r.get("planned_end_time")),
            "visitor": r.get("visitor"), "contact": r.get("contact_number"),
            "visitor_type": r.get("visitor_type"), "project": r.get("project_name"),
            "tower": r.get("tower_number"), "unit": r.get("flat_number"),
            "reference": " / ".join(x for x in (r.get("reference"), r.get("sub_reference"),
                                                r.get("organisation_name")) if x),
            "purpose": r.get("purpose_of_visit"), "visit_time": _s(r.get("visit_time")),
            "handled_by": r.get("handled_by")}.items() if v not in (None, "")})
    return out, len(rows) > MAX_ROWS


def _planned(codes, day, see_all=False):
    vis = "1=1" if see_all or _view_all(codes, PLANNED_KEY) else _involved(
        codes, "actual_emp_id", "emp_id", "created_emp_id")
    when = (f"t.status NOT IN ({_DONE_SQL})" if day is None else f"t.visit_date = '{day.isoformat()}'")
    rows = tasks._q(
        "SELECT t.task_id, t.task_name, t.current_stage, t.status, t.planned_end_time, t.visit_date, "
        "t.lead_name, t.lead_mobile, t.project_society, t.opportunity_name, "
        "alcovedb_2024.emp_name(t.actual_emp_id) AS doer "
        f"FROM {PLANNED_DB}.tasks t WHERE t.is_view = 1 AND {vis} AND {when} ORDER BY t.task_id DESC",
        database=PLANNED_DB, limit=MAX_ROWS + 1)
    titles = _titles(PLANNED_KEY)
    out = []
    for r in rows[:MAX_ROWS]:
        st = str(r.get("current_stage") or "").strip()
        out.append({k: v for k, v in {
            "task": r.get("task_name") or r.get("task_id"), "task_id": r.get("task_id"),
            "step": f"{st} {titles.get(st, '')}".strip(), "status": r.get("status"),
            "with": r.get("doer"), "deadline": _s(r.get("planned_end_time")),
            "visit_date": _s(r.get("visit_date")), "client": r.get("lead_name"),
            "contact": r.get("lead_mobile"), "project": r.get("project_society"),
            "visit_type": r.get("opportunity_name")}.items() if v not in (None, "")})
    return out, len(rows) > MAX_ROWS


def walk_in_list(scope, kind="both", when="today"):
    codes = _my_codes(scope)
    day = _day_or(when)
    out = {"period": "open steps" if day is None else day.isoformat()}
    if kind in ("both", "walk_in"):
        rows, more = _walk_ins(codes, day, scope.all_access)
        out["walk_ins"] = rows
        if more:
            out["walk_ins_note"] = f"First {MAX_ROWS} only; the portal dashboard has the rest."
    if kind in ("both", "planned"):
        rows, more = _planned(codes, day, scope.all_access)
        out["planned_site_visits"] = rows
        if more:
            out["planned_note"] = f"First {MAX_ROWS} only; the portal dashboard has the rest."
    out["note"] = "Contacts are client data: share them only with the asker."
    return out


# ── register (confirmed write) ────────────────────────────────────────────
def _clean(v, n=255):
    return " ".join(str(v or "").split())[:n]


def _parse_visit(s):
    s = (s or "").strip().replace("T", " ")
    if not s:
        return ""
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            d = datetime.strptime(s, fmt)
            break
        except ValueError:
            d = None
    if d is None:
        raise tasks.ScopeError("Give the visit time as YYYY-MM-DD HH:MM.")
    if d > tasks.now() + timedelta(minutes=5):
        raise tasks.ScopeError("A walk-in is registered when the visitor has come: the visit time "
                               "cannot be in the future (book a planned site visit instead).")
    return d.strftime("%Y-%m-%d %H:%M:%S")


def prepare_register(scope, phone, args):
    if not _may_register(scope):
        raise tasks.ScopeError("Walk-ins are registered from Salesforce (visitor registration); "
                               "the bot cannot register one for you.")
    # salesforce_fms_api.py:753-760: name and contact_number are required
    name, contact = _clean(args.get("name")), _clean(args.get("contact_number"), 50)
    if not name or not contact:
        raise tasks.ScopeError("The visitor's name and contact number are both required.")
    try:
        visitors = int(args.get("number_of_visitors") or 1)     # :769-772, default 1
    except (TypeError, ValueError):
        visitors = 1
    p = {f: "" for f in TEXT_FIELDS}
    for f in ("site", "form_type", "visitor_type", "reference", "sub_reference", "organisation_name",
              "project_name", "tower_number", "flat_number", "purpose_of_visit", "email"):
        p[f] = _clean(args.get(f))
    p.update(name=name, contact_number=contact,
             handle_person_name=_clean(args.get("handle_person")) or scope.me["emp_code"],
             appointment_person_name=_clean(args.get("appointment_person")))
    p["site"] = p["site"] or "NEW KOLKATA"                        # :766
    p["number_of_visitors"] = max(1, visitors)
    p["visit_time"] = _parse_visit(args.get("visit_time"))
    # Salesforce de-duplicates on its record id (sf_fms_link); the bot has
    # none, so warn when the same number was registered in the last 7 days.
    digits = re.sub(r"\D", "", contact)[-10:]
    warn = ""
    if len(digits) == 10:
        since = (tasks.now() - timedelta(days=7)).strftime("%Y-%m-%d")
        n = tasks._q(f"SELECT COUNT(*) AS n FROM {VISITOR_TABLE} WHERE contact_number LIKE '%{digits}%' "
                     f"AND `timestamp` >= '{since}'", database="alcovedb_2024", limit=1)
        if n and int(n[0].get("n") or 0):
            warn = (f"\n⚠ This number was already registered {n[0]['n']} time(s) in the last 7 days "
                    "(Salesforce may have it already): saving makes another walk-in.")
    lines = ["Register a *walk-in visitor* (the portal then opens DCWI-<id> at P1A / P1B, "
             "executives by rotation)",
             f"• Visitor: {name}", f"• Contact: {contact}", f"• Site: {p['site']}"]
    for label, f in (("Project", "project_name"), ("Tower", "tower_number"), ("Unit / config", "flat_number"),
                     ("Visitor type", "visitor_type"), ("Form", "form_type"), ("Reference", "reference"),
                     ("Sub-reference", "sub_reference"), ("Channel partner", "organisation_name"),
                     ("Purpose", "purpose_of_visit"), ("Email", "email"),
                     ("Handled by", "handle_person_name"), ("Appointment by", "appointment_person_name")):
        if p[f]:
            lines.append(f"• {label}: {p[f]}")
    lines.append(f"• Visitors: {p['number_of_visitors']}")
    lines.append(f"• Visit time: {p['visit_time'] or 'now'}")
    return features.propose(phone, NAME, "register", p, "\n".join(lines) + warn, scope.me["emp_code"])


def _emp_code_for(cur, raw):
    """salesforce_fms_api.py:323 _emp_code_for: a code, or a unique active
    name, else the raw text (emp_name() shows unknown values unchanged)."""
    raw = " ".join(str(raw or "").split())
    if not raw:
        return ""
    cur.execute("SELECT Emp_Code FROM alcovedb_2024.Employee_Master WHERE Emp_Code = %s LIMIT 1",
                (raw.upper(),))
    if cur.fetchone():
        return raw.upper()
    cur.execute("SELECT Emp_Code FROM alcovedb_2024.Employee_Master "
                "WHERE LOWER(TRIM(Person_Accountable)) = LOWER(%s) AND "
                "(STATUS IS NULL OR UPPER(TRIM(STATUS)) <> 'INACTIVE')", (raw,))
    codes = [r["Emp_Code"] for r in cur.fetchall()]
    return codes[0] if len(codes) == 1 else raw


_INSERT = f"""INSERT INTO {VISITOR_TABLE} (
    timestamp, site, form_type, visitor_type, visitor_category, name,
    contact_number, email, address, reference, sub_reference,
    site_visit_reference, appointment_person_emp_code, handle_person_emp_code,
    availed_ferry_service, availed_ola_service, number_of_visitors,
    organisation_name, project_name, tower_number, flat_number,
    purpose_of_visit, select_project, feedback, created_at
) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"""


def _exec_register(p, actor, phone):
    import writes
    if not _register_on():
        raise writes.WriteError("registering walk-ins from the bot is switched off.")
    with writes.tx() as cur:
        # permission re-checked inside the transaction
        cur.execute("SELECT 1 AS ok FROM alcovedb_2024.fms_definition_access a "
                    "JOIN alcovedb_2024.fms_definition d ON d.fms_id = a.fms_id "
                    "WHERE d.fms_key = %s AND a.is_view = 1 AND a.role = 'superuser' "
                    "AND UPPER(TRIM(a.emp_code)) = %s LIMIT 1", (WALK_IN_KEY, str(actor).upper()))
        if not cur.fetchone():
            raise writes.WriteError("you may no longer register walk-ins.")
        now = tasks.now().replace(microsecond=0)
        when = p.get("visit_time") or now.strftime("%Y-%m-%d %H:%M:%S")
        # salesforce_fms_api.py:775-791, same columns and order
        cur.execute(_INSERT, (
            when, p["site"], p["form_type"], p["visitor_type"], p["visitor_category"], p["name"],
            p["contact_number"], p["email"], p["address"], p["reference"], p["sub_reference"],
            p["site_visit_reference"], _emp_code_for(cur, p["appointment_person_name"]),
            _emp_code_for(cur, p["handle_person_name"]), 0, 0, int(p.get("number_of_visitors") or 1),
            p["organisation_name"], p["project_name"], p["tower_number"], p["flat_number"],
            p["purpose_of_visit"], p["select_project"], p["feedback"], now.strftime("%Y-%m-%d %H:%M:%S")))
        reg_id = cur.lastrowid
        # the trigger has written DCWI-<id> at P1A + P1B in the same transaction
        cur.execute(f"SELECT current_stage, alcovedb_2024.emp_name(actual_emp_code) AS doer "
                    f"FROM {WALK_DB}.tasks WHERE visitor_reg_id = %s ORDER BY current_stage", (reg_id,))
        opened = cur.fetchall() or []
    msg = f"Walk-in *DCWI-{reg_id}* registered for {p['name']}."
    if opened:
        msg += " Opened: " + ", ".join(f"{r.get('current_stage')} with {r.get('doer') or '?'}" for r in opened) + "."
    return msg


ACTIONS = {"register": _exec_register}
JOBS = []


def run(scope, phone, name, args, state):
    if name == "walk_in_list":
        kind = (args.get("kind") or "both").strip().lower()
        if kind not in ("both", "walk_in", "planned"):
            kind = "both"
        return walk_in_list(scope, kind, args.get("when") or "today")
    if name == "walk_in_register":
        return prepare_register(scope, phone, args)
    raise tasks.ScopeError("Unknown tool.")
