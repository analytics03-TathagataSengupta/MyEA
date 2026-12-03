"""
Things the bot can DO, not just read: delegations, support tickets, FMS
raise and submit, leave, the HOD's task handover, plus the employee
directory (read-only).

Every write is two steps (owner's rule, 03-Dec-2026: always confirm):

  prepare_*()  checks permission and the fields, then stores ONE pending
               action for the asker's phone (store kv "pending.<phone>")
               and returns a summary the model reads back to them;
  execute()    runs only when the asker's next message is a plain "yes"
               (bot.py decides that, not the model), within CONFIRM_TTL_MIN.

Who may do what (access.py tiers, plus each portal's own rule):
  delegation   to anyone in the asker's scope: themselves, their HOD team,
               their doers, an EA's director's doers; full access: anyone.
  ticket       any active employee as solver (the intrasite's own rule).
  FMS raise    the FMS Engine's fms_can_raise (raise_open, raiser role, P1 doer).
  FMS submit   the engine's fms_submitters (the step's doer / pool, superuser);
               the full-access list may submit any step (owner, 03-Dec-2026).
  leave        everyone, for themselves (HRMS People rules; mirrored into the
               intrasite leave_applications).
  handover     the applicant's HOD, answering the bot's message.

SQL here takes values only as bound parameters (pymysql %s) on the write
connection; identifiers come from code or the FMS Engine's definitions.
"""

import json
import logging
import re
import time
from datetime import date, datetime, timedelta

import requests

import access
import config
import store
import tasks
import whatsapp
import writes

log = logging.getLogger("actions")

# ── confirmation ────────────────────────────────────────────────────────────
_YES_W = (r"yes|y|yeah|yep|ok|okay|confirm|confirmed|sure|proceed|haan|ha|haa|han|hanji|ji|"
          r"theek hai|thik hai|thik ache|hya|hyan|accha|achha|kar do|karo|koro|kore dao|"
          r"হ্যাঁ|হ্যা|ঠিক আছে|হাঁ|हाँ|हां|हा|जी|ठीक है")
_NO_W = r"no|n|nope|cancel|stop|don'?t|na|nah|nahi|nahin|mat karo|thak|na thak|না|নাহ|বাতিল|नहीं|ना|रद्द"
_POLITE = r"(?:\s+(?:ji|please|pls|sir|madam|maam|do it|go ahead|kar do|karo|do|it|confirm|thanks|thank you|dada|di))*"
_YES = re.compile(rf"^\s*(?:{_YES_W})(?:\s+(?:{_YES_W}))*{_POLITE}[\s.!👍✅🙏]*$", re.I)
_NO = re.compile(rf"^\s*(?:{_NO_W})(?:\s+(?:{_NO_W}))*{_POLITE}[\s.!❌]*$", re.I)


def is_yes(text):
    return bool(_YES.match(text or ""))


def is_no(text):
    return bool(_NO.match(text or ""))


def propose(phone, action, params, summary, actor):
    store.put("pending." + phone, {"action": action, "params": params, "summary": summary,
                                   "actor": actor, "at": time.time()})
    return {"status": "awaiting_confirmation", "summary": summary,
            "tell_asker": "Read this summary back and ask them to reply YES to confirm or NO to "
                          "cancel. Nothing is saved until they say yes."}


def pending(phone):
    p = store.get("pending." + phone)
    if p and time.time() - p.get("at", 0) > config.CONFIRM_TTL_MIN * 60:
        store.delete("pending." + phone)
        return None
    return p


def clear(phone):
    store.delete("pending." + phone)


# ── people ──────────────────────────────────────────────────────────────────
_NAME_SAFE = re.compile(r"[^A-Za-z .]")
_EMP_COLS = ("e.Emp_Code, e.Person_Accountable AS name, e.Designation, e.Department, e.Company, "
             "e.Location, e.Email_ID_Official AS email, e.Contact_number AS phone, "
             "alcovedb_2024.emp_name(e.HOD_ID) AS hod, "
             "alcovedb_2024.emp_name(e.Reporting_Manager_ID) AS reporting_manager, "
             "alcovedb_2024.emp_name(e.Reporting_DOER_id) AS reporting_director")


def directory(query):
    """Business-card fields only (HRMS contact card): never personal phone,
    DOB, address, salary, KYC or emergency contacts."""
    q = (query or "").strip()
    up = q.upper()
    if tasks._CODE_RE.match(up):
        where = f"e.Emp_Code = '{up}'"
    else:
        words = [w for w in _NAME_SAFE.sub(" ", q).split() if w]
        if not words or sum(len(w) for w in words) < 3:
            raise tasks.ScopeError("Give at least three letters of a name, a department or a designation.")
        like = "%" + "%".join(words) + "%"
        where = (f"(e.Person_Accountable LIKE '{like}' OR e.Department LIKE '{like}' "
                 f"OR e.Designation LIKE '{like}')")
    rows = tasks._q(f"SELECT {_EMP_COLS} FROM alcovedb_2024.Employee_Master e "
                    f"WHERE UPPER(TRIM(COALESCE(e.STATUS,''))) <> 'INACTIVE' AND {where} "
                    f"ORDER BY e.Person_Accountable", limit=20)
    return [{k: (v.strip() if isinstance(v, str) else v) for k, v in r.items() if v not in (None, "")}
            for r in rows]


def find_one(query, scope=None):
    """Exactly one active employee by code or name (inside `scope` unless it
    is None or full access). Raises ScopeError with the candidates."""
    if scope is not None and not scope.all_access:
        codes = tasks.resolve_people(scope, query)
    else:
        q = (query or "").strip()
        if tasks._CODE_RE.match(q.upper()):
            codes = [q.upper()]
        else:
            codes = [r["Emp_Code"].strip().upper() for r in directory(q)]
    if not codes:
        raise tasks.ScopeError(f"No active employee matches '{query}'.")
    if len(codes) > 1:
        names = tasks.names_for(codes[:8])
        raise tasks.ScopeError("More than one person matches: " + ", ".join(
            f"{names.get(c, c)} ({c})" for c in codes[:8]) + ". Ask which one (name or code).")
    emp = employee(codes[0])
    if not emp:
        raise tasks.ScopeError(f"{codes[0]} is not an active employee.")
    return emp


def employee(code):
    rows = tasks._q(
        "SELECT Emp_Code, Person_Accountable AS name, Designation, Department, HOD_ID, "
        "Reporting_DOER_id, Reporting_Manager_ID, STATUS, "
        "COALESCE(NULLIF(TRIM(Whatsapp),''), Contact_number) AS wa "
        f"FROM alcovedb_2024.Employee_Master WHERE Emp_Code = '{tasks._code(code)}' "
        "AND UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE'", limit=1)
    if not rows:
        return None
    r = rows[0]
    return {"code": r["Emp_Code"].strip().upper(), "name": (r.get("name") or "").strip(),
            "designation": (r.get("Designation") or "").strip(),
            "department": (r.get("Department") or "").strip(),
            "hod": (r.get("HOD_ID") or "").strip().upper(),
            "rdoer": (r.get("Reporting_DOER_id") or "").strip().upper(),
            "rmanager": (r.get("Reporting_Manager_ID") or "").strip().upper(),
            "wa": _wa_digits(r.get("wa"))}


def _wa_digits(raw):
    """First number in the field, as 91XXXXXXXXXX (fields sometimes hold two)."""
    for part in re.split(r"[,/;]| {2,}", str(raw or "")):
        d = re.sub(r"\D", "", part)
        if len(d) >= 10:
            return "91" + d[-10:] if len(d) in (10, 11) or d.startswith("0") else d
    return ""


def notify(code_or_emp, text, key):
    """WhatsApp a colleague from the bot's number. Best effort."""
    emp = code_or_emp if isinstance(code_or_emp, dict) else employee(code_or_emp)
    if not emp or not emp.get("wa"):
        return False
    try:
        whatsapp.send_text(emp["wa"], text, key[:190])
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("notify %s failed: %s", emp.get("code"), exc)
        return False


# ── dates ───────────────────────────────────────────────────────────────────
def _parse_dt(s, default_time="23:00"):
    s = (s or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    try:
        d = datetime.strptime(s, "%Y-%m-%d")
        h, m = map(int, default_time.split(":"))
        return d.replace(hour=h, minute=m)
    except ValueError:
        raise tasks.ScopeError(f"Give the date as YYYY-MM-DD (and time HH:MM if needed), not '{s}'.")


def _parse_d(s):
    try:
        return datetime.strptime((s or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        raise tasks.ScopeError(f"Give the date as YYYY-MM-DD, not '{s}'.")


def _now():
    return tasks.now().replace(tzinfo=None)


# ═══════════════════════════════════════════════════════════════════════════
#  DELEGATION  (New Intrasite V2 /new_delegation, APP.py:16172)
# ═══════════════════════════════════════════════════════════════════════════
def prepare_delegation(scope, phone, who, task_name, due, remarks=""):
    doer = find_one(who, scope)
    if not scope.allows(doer["code"]):
        raise tasks.ScopeError(f"You can delegate only to yourself and the people under you; "
                               f"{doer['name']} is not.")
    name = (task_name or "").strip()
    if len(name) < 3:
        raise tasks.ScopeError("What is the task? Give a short task name.")
    when = _parse_dt(due)
    if when <= _now():
        raise tasks.ScopeError("That due time has already passed. Give a future date and time.")
    if when.weekday() == 6:
        raise tasks.ScopeError("The delegation form does not allow a Sunday. Pick another day.")
    actor = scope.me["emp_code"]
    params = {"doer": doer["code"], "task_name": name[:500], "due": when.strftime("%Y-%m-%d %H:%M"),
              "remarks": (remarks or "").strip()[:1000]}
    summary = (f"New delegation\n• To: {doer['name']} ({doer['code']})\n• Task: {name}\n"
               f"• Due: {when:%d %b %Y, %H:%M}" + (f"\n• Remarks: {params['remarks']}" if params["remarks"] else ""))
    return propose(phone, "delegation", params, summary, actor)


def _exec_delegation(p, actor):
    doer = employee(p["doer"])
    if not doer:
        raise writes.WriteError("That person is no longer active.")
    with writes.tx() as cur:
        day = datetime.utcnow().strftime("%Y%m%d")
        cur.execute("SELECT COUNT(*) AS n FROM alcovedb_2024.delegation_tasks")
        n = cur.fetchone()["n"] + 1
        while True:                     # the portal's COUNT-based id, made collision-safe
            task_id = f"DEL-{day}-{n:04d}"
            cur.execute("SELECT 1 FROM alcovedb_2024.delegation_tasks WHERE task_id = %s LIMIT 1", (task_id,))
            if not cur.fetchone():
                break
            n += 1
        cur.execute(
            "INSERT INTO alcovedb_2024.delegation_tasks "
            "(task_id, emp_code, designation, department, reporting_doer_emp_code, task_name, "
            " first_complete_date, final_complete_date, remarks, created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (task_id, doer["code"], doer["designation"], doer["department"], doer["rdoer"] or None,
             p["task_name"], p["due"], p["due"], p["remarks"], actor))
    if doer["code"] != actor:
        by = (employee(actor) or {}).get("name") or actor
        notify(doer, f"*New task delegated to you*\nTask: {p['task_name']}\nID: {task_id}\n"
                     f"By: {by}\nDue: {datetime.strptime(p['due'], '%Y-%m-%d %H:%M'):%d %b %Y, %H:%M}",
               f"ea-deleg-{task_id}")
    return f"Delegation *{task_id}* created for {doer['name']}, due {p['due']}."


# ═══════════════════════════════════════════════════════════════════════════
#  SUPPORT TICKET  (the intrasite's own bot API, /api/support_ticket/create)
# ═══════════════════════════════════════════════════════════════════════════
def prepare_ticket(scope, phone, solver, task_name, due):
    s = find_one(solver)                      # any active employee, as on the portal
    if s["code"] == scope.me["emp_code"]:
        raise tasks.ScopeError("You cannot raise a ticket on yourself.")
    name = (task_name or "").strip()
    if len(name) < 3:
        raise tasks.ScopeError("What should the ticket say? Give the task.")
    when = _parse_dt(due, "18:00")
    if when.date() <= _now().date():
        raise tasks.ScopeError("A ticket's completion date must be tomorrow or later.")
    params = {"solver": s["code"], "task_name": name[:500], "due": when.strftime("%Y-%m-%d %H:%M")}
    summary = (f"New support ticket\n• Solver: {s['name']} ({s['code']})\n• Task: {name}\n"
               f"• Complete by: {when:%d %b %Y, %H:%M} (moved past Sundays/holidays by the portal)")
    return propose(phone, "ticket", params, summary, scope.me["emp_code"])


def _exec_ticket(p, actor):
    if not config.ST_API_KEY:
        raise writes.WriteError("Ticket raising is not set up (ST_API_KEY missing).")
    r = requests.post(config.INTRASITE_URL + "/api/support_ticket/create", timeout=30, json={
        "api_key": config.ST_API_KEY, "raiser_emp_code": actor, "solver_emp_code": p["solver"],
        "task_name": p["task_name"], "complete_date": p["due"]})
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or body.get("status") != "ok":
        raise writes.WriteError(f"The intrasite refused the ticket: {body.get('error') or r.status_code}")
    return (f"Ticket *ST-{body['ticket_id']}* raised. Complete by {body.get('complete_date')}; "
            f"PC: {body.get('pc_name')}. The solver has been notified.")


# ═══════════════════════════════════════════════════════════════════════════
#  FMS  (FMS Engine, run in-process: writes.engine)
# ═══════════════════════════════════════════════════════════════════════════
def _field_view(f):
    opts = f.get("options")
    if isinstance(opts, dict):
        opts = opts.get("values") or opts.get("options") or None
    if isinstance(opts, list):
        opts = [o.get("label") or o.get("value") if isinstance(o, dict) else o for o in opts][:40]
    v = {"key": f.get("field_key"), "label": f.get("label"), "type": f.get("type"),
         "required": bool(f.get("required"))}
    if opts:
        v["options"] = opts
    if f.get("show_if"):
        v["only_when"] = f.get("show_if")
    return v


def fms_raisable(scope):
    actor = scope.me["emp_code"]
    out = []
    with writes.engine_ctx(actor) as e:
        for d in e.fms_list_definitions():
            if (d.get("status") or "") != "published":
                continue
            try:
                defn = e.fms_def(d["fms_key"])
                if defn and e.fms_can_raise(defn, actor):
                    out.append({"fms_key": d["fms_key"], "title": d.get("title"),
                                "group": d.get("menu_group")})
            except Exception:  # noqa: BLE001 - one broken definition must not hide the rest
                log.exception("fms_can_raise %s", d.get("fms_key"))
    return out


def _raise_form(e, defn, actor):
    fields = e._resolve_field_options(defn, defn["forms"].get(int(defn["raise_form_id"] or 0), []), actor)
    fixed = e.fms_fixed_project(defn)
    projects = ([] if fixed else [p.get("name") for p in e.fms_project_rows() if p.get("name")]
                + list(defn.get("project_values") or []))
    return fields, fixed, projects


def fms_raise_form(scope, fms_key):
    actor = scope.me["emp_code"]
    with writes.engine_ctx(actor) as e:
        defn = e.fms_def(fms_key)
        if not defn:
            raise tasks.ScopeError(f"No FMS called '{fms_key}'. Use fms_raisable for the list.")
        if not e.fms_can_raise(defn, actor):
            raise tasks.ScopeError(f"You are not allowed to raise tasks in {defn['title']}.")
        fields, fixed, projects = _raise_form(e, defn, actor)
        tc = defn.get("tracker_config") or {}
        return {"fms_key": defn["fms_key"], "title": defn["title"], "task_name": "required",
                "project": f"fixed: {fixed}" if fixed else {"required": True, "options": projects[:60]},
                "fields": [_field_view(f) for f in fields],
                "remark_required": bool(tc.get("raise_remark_required")),
                "attachment_required": bool(tc.get("raise_attachment_required"))}


def prepare_fms_raise(scope, phone, fms_key, task_name, project="", values=None, remark="",
                      attach_last_file=False):
    actor = scope.me["emp_code"]
    values = {str(k): v for k, v in (values or {}).items()}
    with writes.engine_ctx(actor) as e:
        defn = e.fms_def(fms_key)
        if not defn:
            raise tasks.ScopeError(f"No FMS called '{fms_key}'.")
        if not e.fms_can_raise(defn, actor):
            raise tasks.ScopeError(f"You are not allowed to raise tasks in {defn['title']}.")
        fields, fixed, projects = _raise_form(e, defn, actor)
        files = {"attachment": "pending-upload"} if attach_last_file else {}
        errs = e.fms_validate_values(fields, values, files, e.fms_project_rows())
        if not (task_name or "").strip():
            errs = ["Task name is required."] + list(errs or [])
        if not fixed and not (project or "").strip() and not any(f.get("type") == "project" for f in fields):
            errs = ["Project is required."] + list(errs or [])
        if errs:
            raise tasks.ScopeError("Missing or invalid: " + "; ".join(map(str, errs)))
    if attach_last_file and not _media(phone):
        raise tasks.ScopeError("Send the file on WhatsApp first, then ask again.")
    params = {"fms_key": defn["fms_key"], "task_name": task_name.strip(), "project": (project or "").strip(),
              "values": values, "remark": (remark or "").strip(), "attach": bool(attach_last_file)}
    lines = [f"Raise a new task in *{defn['title']}*", f"• Task: {params['task_name']}"]
    if fixed or params["project"]:
        lines.append(f"• Project: {fixed or params['project']}")
    labels = {f.get("field_key"): f.get("label") for f in fields}
    lines += [f"• {labels.get(k, k)}: {v}" for k, v in values.items()]
    if params["remark"]:
        lines.append(f"• Remark: {params['remark']}")
    if params["attach"]:
        lines.append(f"• Attachment: {_media(phone).get('name') or 'the file you sent'}")
    return propose(phone, "fms_raise", params, "\n".join(lines), actor)


def _exec_fms_raise(p, actor, phone):
    files = {}
    with writes.engine_ctx(actor) as e:
        if p.get("attach"):
            files["attachment"] = _upload_media(phone, p["fms_key"])
        try:
            tid = e.fms_raise(p["fms_key"], p["task_name"], p["project"], p["values"], files, actor,
                              source="manual", remark=p["remark"])
        except e.FmsError as exc:
            raise writes.WriteError(str(exc))
        defn = e.fms_def(p["fms_key"])
        doer, stage = _task_doer(e, defn, tid)
    msg = f"Task *#{tid}* raised in {defn['title']}" + (f", now at {stage}" if stage else "") + "."
    if doer and doer != actor:
        notify(doer, f"*New FMS task for you*\n{defn['title']} #{tid}: {p['task_name']}\nStep: {stage}",
               f"ea-fmsr-{p['fms_key']}-{tid}")
        msg += f" {(employee(doer) or {}).get('name') or doer} has been notified."
    return msg


def _task_doer(e, defn, task_id):
    conn = e._conn(e.REG)
    try:
        with conn.cursor() as cur:
            t = e._fetch_task(cur, defn, task_id)
    finally:
        conn.close()
    if not t:
        return None, None
    doer = str(t.get("actual_doer") or "").split(",")[0].strip().upper() or None
    return doer, t.get("current_stage")


def _load_task(e, task_db, task_id):
    """(defn, task) for a task on task_db, whichever FMS definition owns it."""
    defs = e.fms_defs_by_db(task_db)
    if not defs:
        raise tasks.ScopeError(f"'{task_db}' is not an FMS run by the FMS Engine; submit it on the portal.")
    conn = e._conn(e.REG)
    try:
        with conn.cursor() as cur:
            task = e._fetch_task(cur, defs[0], task_id)
            if not task:
                raise tasks.ScopeError(f"No open task #{task_id} in {task_db}.")
            defn = e.fms_def_for_stage(task_db, task.get("current_stage")) or defs[0]
            if defn is not defs[0]:
                task = e._fetch_task(cur, defn, task_id)
    finally:
        conn.close()
    return defn, task


def _submit_check(e, scope, defn, task):
    actor = scope.me["emp_code"]
    if actor in set(e.fms_submitters(defn, task)):
        return False
    if scope.all_access:
        return True                       # full access may submit any step (owner's rule)
    raise tasks.ScopeError(f"Step {task.get('current_stage')} of #{task.get('task_id')} is not assigned to you.")


def fms_step_form(scope, task_db, task_id):
    actor = scope.me["emp_code"]
    with writes.engine_ctx(actor) as e:
        defn, task = _load_task(e, task_db, task_id)
        override = _submit_check(e, scope, defn, task)
        code = task.get("current_stage")
        st = defn["steps"].get(code) or {}
        fields = defn["forms"].get(int(st["form_id"]), []) if st.get("form_id") else []
        fields = e._resolve_field_options(defn, fields, actor)
        return {"fms": defn["title"], "fms_key": defn["fms_key"], "task_id": task_id,
                "task": task.get("task_name"), "project": task.get("project"),
                "step": code, "step_title": st.get("title"), "how": st.get("how_text"),
                "due": str(task.get("planned_end_time") or ""),
                "decisions": [{"label": d.get("label"), "remark_required": bool(d.get("needs_remark", 1)),
                               "attachment_required": bool(d.get("needs_attachment"))}
                              for d in e.fms_step_options(defn, code)],
                "remark": "required unless the chosen decision says otherwise",
                "fields": [_field_view(f) for f in fields],
                **({"note": "You are not this step's doer; you submit it with full access."}
                   if override else {})}


def prepare_fms_submit(scope, phone, task_db, task_id, decision="", remark="", values=None,
                       attach_last_file=False):
    actor = scope.me["emp_code"]
    values = {str(k): v for k, v in (values or {}).items()}
    with writes.engine_ctx(actor) as e:
        defn, task = _load_task(e, task_db, task_id)
        override = _submit_check(e, scope, defn, task)
        code = task.get("current_stage")
        st = defn["steps"].get(code) or {}
        opts = e.fms_step_options(defn, code)
        chosen = None
        if opts:
            chosen = next((o for o in opts if str(o.get("label")).lower() == (decision or "").strip().lower()), None)
            if not chosen:
                raise tasks.ScopeError("Choose the decision: " + ", ".join(str(o.get("label")) for o in opts))
        needs_remark = (not opts) or int((chosen or {}).get("needs_remark", 1) or 0) == 1 \
            or (chosen or {}).get("counts_as") == "cancel"
        if needs_remark and not (remark or "").strip():
            raise tasks.ScopeError("A remark is required for this step.")
        if chosen and int(chosen.get("needs_attachment") or 0) == 1 and not attach_last_file:
            raise tasks.ScopeError("This decision needs an attachment: send the file on WhatsApp, then ask again.")
        if attach_last_file and not _media(phone):
            raise tasks.ScopeError("Send the file on WhatsApp first, then ask again.")
        if st.get("form_id"):
            fields = e._resolve_field_options(defn, defn["forms"].get(int(st["form_id"]), []), actor)
            vv = {**values, "__decision": (chosen or {}).get("label") or ""}
            files = {"attachment": "pending-upload"} if attach_last_file else {}
            errs = e.fms_validate_values(fields, vv, files, e.fms_project_rows())
            if errs:
                raise tasks.ScopeError("Missing or invalid: " + "; ".join(map(str, errs)))
            labels = {f.get("field_key"): f.get("label") for f in fields}
        else:
            labels = {}
    params = {"fms_key": defn["fms_key"], "task_db": task_db, "task_id": task_id, "stage": code,
              "decision": (chosen or {}).get("label") or "", "remark": (remark or "").strip(),
              "values": values, "attach": bool(attach_last_file), "override": bool(override)}
    lines = [f"Submit *{defn['title']}* #{task_id}, step {code}" + (f" ({st.get('title')})" if st.get("title") else ""),
             f"• Task: {task.get('task_name')}"]
    if params["decision"]:
        lines.append(f"• Decision: {params['decision']}")
    if params["remark"]:
        lines.append(f"• Remark: {params['remark']}")
    lines += [f"• {labels.get(k, k)}: {v}" for k, v in values.items()]
    if params["attach"]:
        lines.append(f"• Attachment: {_media(phone).get('name') or 'the file you sent'}")
    if override:
        lines.append("• (submitted by you with full access; the step's doer is someone else)")
    return propose(phone, "fms_submit", params, "\n".join(lines), actor)


_submit_lock = __import__("threading").Lock()


def _exec_fms_submit(p, actor, phone):
    with writes.engine_ctx(actor) as e:
        files = {"attachment": _upload_media(phone, p["fms_key"])} if p.get("attach") else {}
        with _submit_lock:
            orig = e.fms_submitters
            if p.get("override"):
                e.fms_submitters = lambda defn, task: set(orig(defn, task)) | {actor}
            try:
                res = e.fms_submit(p["fms_key"], p["task_id"], p["decision"] or None, p["remark"],
                                   p["values"], files, actor, expected_stage=p["stage"])
            except e.FmsError as exc:
                raise writes.WriteError(str(exc))
            finally:
                e.fms_submitters = orig
        defn = e.fms_def(p["fms_key"])
        doer, stage = _task_doer(e, defn, p["task_id"])
    msg = res.get("message") or f"Submitted: {res.get('from')} → {res.get('to')}."
    if doer and doer != actor and res.get("kind") not in ("end", "cancel"):
        notify(doer, f"*FMS step for you*\n{defn['title']} #{p['task_id']}\nNow at: {stage}",
               f"ea-fmss-{p['fms_key']}-{p['task_id']}-{stage}")
        msg += f" Next: {stage}, {(employee(doer) or {}).get('name') or doer} notified."
    return msg


# ── WhatsApp files the asker sent (stashed by bot.py, uploaded on use) ─────
def _media(phone):
    m = store.get("media." + phone)
    if m and time.time() - m.get("at", 0) < config.CONFIRM_TTL_MIN * 60:
        return m
    return None


def _upload_media(phone, fms_key):
    """The asker's last WhatsApp file → the intrasite bucket, at the FMS
    Engine's own layout (fms_uploads/<slug(fms_<key>)>/<ts>_<name>)."""
    import attachments
    m = _media(phone)
    if not m:
        raise writes.WriteError("The file you sent has expired; send it again.")
    data, mime = whatsapp.download_media(m["msg"])
    with writes.engine_ctx() as e:
        import fms_common
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", m.get("name") or "attachment")[:150]
        rel = f"fms_uploads/{fms_common.slugify('fms_' + fms_key)}/{datetime.now():%Y%m%d%H%M%S}_{name}"
    s3, cfg = attachments._client("intrasite")
    prefix = (cfg.get("prefix") or "").strip("/")
    key = (prefix + "/" if prefix else "") + "static/" + rel
    s3.put_object(Bucket=cfg["bucket"], Key=key, Body=data, ContentType=mime or "application/octet-stream")
    return rel


# ═══════════════════════════════════════════════════════════════════════════
#  LEAVE  (HRMS People rules + mirror into the intrasite leave_applications)
# ═══════════════════════════════════════════════════════════════════════════
def leave_types(scope):
    actor = scope.me["emp_code"]
    pol = writes.hrms_policy()
    with writes.hrms_tx() as cur:
        cur.execute("SELECT lt.leave_code, lt.name, lt.max_consecutive, lt.allow_negative, "
                    "COALESCE(lb.closing,0) AS available FROM people.leave_type lt "
                    "LEFT JOIN people.leave_balance lb ON lb.leave_code = lt.leave_code "
                    "AND lb.emp_code = %s AND lb.period_year = %s WHERE lt.active = 1 ORDER BY lt.sequence",
                    (actor, pol.leave_year_of(date.today())))
        return [{"code": r["leave_code"], "name": r["name"], "available_days": float(r["available"]),
                 **({"max_consecutive": r["max_consecutive"]} if r["max_consecutive"] else {}),
                 **({"no_balance_needed": True} if r["allow_negative"] else {})} for r in cur.fetchall()]


def _leave_check(cur, pol, me, leave_code, from_date, to_date, portion):
    """HRMS blueprints/leave.py _submit_request, minus the form: returns
    (ltype, days, charged, approver, warnings) or raises ScopeError."""
    cur.execute("SELECT * FROM people.leave_type WHERE leave_code = %s AND active = 1", (leave_code,))
    ltype = cur.fetchone()
    if not ltype:
        raise tasks.ScopeError("Choose a valid leave type (see leave_types).")
    if to_date < from_date:
        raise tasks.ScopeError("The end date cannot be before the start date.")
    if portion != "full" and from_date != to_date:
        raise tasks.ScopeError("A half day can only be applied for on a single date.")
    cur.execute("SELECT week_off_pattern FROM people.employee_profile_ext WHERE emp_code = %s", (me,))
    ext = cur.fetchone()
    week_off = {d.strip().upper() for d in ((ext or {}).get("week_off_pattern") or "SUN").split(",") if d.strip()}
    days = pol.expand_leave_days(me, from_date, to_date, ltype, portion, week_off)
    charged = sum(d["units"] for d in days if d["is_charged"])
    if charged <= 0:
        raise tasks.ScopeError("That range contains no working days to charge.")
    cur.execute("SELECT lr.req_id FROM people.leave_request_day lrd JOIN people.leave_request lr "
                "ON lr.req_id = lrd.req_id WHERE lrd.emp_code = %s AND lrd.leave_date BETWEEN %s AND %s "
                "AND lr.status IN ('pending','approved') LIMIT 1", (me, from_date, to_date))
    if cur.fetchone():
        raise tasks.ScopeError("You already have a leave request covering one of those dates.")
    if not ltype["allow_negative"]:
        cur.execute("SELECT COALESCE(closing,0) AS closing FROM people.leave_balance "
                    "WHERE emp_code = %s AND leave_code = %s AND period_year = %s",
                    (me, leave_code, pol.leave_year_of(from_date)))
        bal = cur.fetchone()
        available = float(bal["closing"]) if bal else 0.0
        if charged > available:
            raise tasks.ScopeError(f"You have {available:g} day(s) of {ltype['name']} available and "
                                   f"this request is for {charged:g}.")
    if ltype["max_consecutive"] and charged > ltype["max_consecutive"]:
        raise tasks.ScopeError(f"{ltype['name']} allows at most {ltype['max_consecutive']} consecutive day(s).")
    violations = pol.check_leave_request(me, leave_code, ltype, from_date, to_date, charged)
    blocking = [v for v in violations if v["blocking"]]
    if blocking:
        raise tasks.ScopeError(" ".join(f"{v['message']} ({v['page']})" for v in blocking))
    approver = _approver(cur, me, "hod" if any(v["needs_hod"] for v in violations) else None)
    if not approver:
        raise tasks.ScopeError("No reporting manager or HOD is recorded for you, so nobody can approve "
                               "this. Please contact HR.")
    return ltype, days, charged, approver, [f"{v['message']} ({v['page']})" for v in violations]


def _approver(cur, me, prefer=None):
    """HRMS core/rbac.py approver_for / hod_for: names from codes, skipping
    inactive people and the applicant."""
    cur.execute("SELECT Reporting_Manager_ID, HOD_ID, Reporting_DOER_id FROM alcovedb_2024.employee_master "
                "WHERE Emp_Code = %s", (me,))
    row = cur.fetchone() or {}
    order = [("HOD_ID", "hod")] if prefer == "hod" else []
    order += [("Reporting_Manager_ID", "reporting_manager"), ("HOD_ID", "hod"), ("Reporting_DOER_id", "doer")]
    for key, role in order:
        code = (row.get(key) or "").strip()
        if not code or code == me:
            continue
        cur.execute("SELECT Emp_Code, Person_Accountable FROM alcovedb_2024.employee_master "
                    "WHERE Emp_Code = %s AND STATUS <> 'INACTIVE'", (code,))
        a = cur.fetchone()
        if a:
            return {"emp_code": a["Emp_Code"], "name": (a["Person_Accountable"] or "").strip(), "role": role}
    return None


def prepare_leave(scope, phone, leave_code, from_date, to_date, portion="full", reason="",
                  address_on_leave="", contact_number=""):
    me = scope.me["emp_code"]
    portion = portion if portion in ("full", "first_half", "second_half") else "full"
    f, t = _parse_d(from_date), _parse_d(to_date)
    pol = writes.hrms_policy()
    with writes.hrms_tx() as cur:
        ltype, _days, charged, approver, warnings = _leave_check(cur, pol, me, (leave_code or "").upper(),
                                                                 f, t, portion)
    if not (reason or "").strip():
        raise tasks.ScopeError("Please give a reason for the leave.")
    params = {"leave_code": ltype["leave_code"], "from": f.isoformat(), "to": t.isoformat(),
              "portion": portion, "reason": reason.strip()[:500],
              "address": (address_on_leave or "").strip()[:255], "contact": (contact_number or "").strip()[:30]}
    lines = [f"Leave application ({ltype['name']})",
             f"• {f:%d %b %Y}" + (f" to {t:%d %b %Y}" if t != f else "")
             + (f" ({portion.replace('_', ' ')})" if portion != "full" else ""),
             f"• Days charged: {charged:g}", f"• Reason: {params['reason']}",
             f"• Goes to: {approver['name']} ({approver['role'].replace('_', ' ')}) for approval",
             "• Your HOD will be asked who takes over your open delegations, checklist and tickets."]
    lines += [f"• Note: {w}" for w in warnings]
    return propose(phone, "leave", params, "\n".join(lines), me)


def _exec_leave(p, actor):
    pol = writes.hrms_policy()
    f, t = _parse_d(p["from"]), _parse_d(p["to"])
    with writes.hrms_tx() as cur:
        ltype, days, charged, approver, _w = _leave_check(cur, pol, actor, p["leave_code"], f, t, p["portion"])
        cur.execute("INSERT INTO people.leave_request (emp_code, leave_code, from_date, to_date, days, "
                    "calendar_days, reason, address_on_leave, contact_number, handover_to, handover_note, "
                    "status, current_level, applied_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'','',"
                    "'pending',1,NOW())",
                    (actor, p["leave_code"], f, t, charged, (t - f).days + 1, p["reason"], p["address"], p["contact"]))
        req_id = cur.lastrowid
        for d in days:
            cur.execute("INSERT INTO people.leave_request_day (req_id, emp_code, leave_date, portion, units, "
                        "is_charged) VALUES (%s,%s,%s,%s,%s,%s)",
                        (req_id, actor, d["date"], d["portion"], d["units"], d["is_charged"]))
        cur.execute("INSERT INTO people.leave_approval (req_id, level, approver_role, approver_code, decision) "
                    "VALUES (%s, 1, %s, %s, 'pending')", (req_id, approver["role"], approver["emp_code"]))
        cur.execute("INSERT INTO people.leave_balance (emp_code, leave_code, period_year, accrued, granted, "
                    "availed, encumbered, updated_at) VALUES (%s,%s,%s,0,0,0,%s,NOW()) ON DUPLICATE KEY UPDATE "
                    "encumbered = GREATEST(0, encumbered + VALUES(encumbered)), updated_at = NOW()",
                    (actor, p["leave_code"], pol.leave_year_of(f), charged))
        me = employee(actor) or {"name": actor}
        cur.execute("INSERT INTO people.notification (emp_code, module, title, body, link_url, created_at) "
                    "VALUES (%s,'leave',%s,%s,'/leave/approvals',NOW())",
                    (approver["emp_code"], f"Leave request from {me['name']}"[:160],
                     f"{ltype['name']}, {charged:g} day(s) from {f:%d %b %Y}. (via WhatsApp assistant)"[:500]))
        # Mirror for the intrasite's Leave Task transfer pages (owner: both systems).
        cur.execute("SELECT Reporting_Manager_ID FROM alcovedb_2024.employee_master WHERE Emp_Code = %s", (actor,))
        rm = ((cur.fetchone() or {}).get("Reporting_Manager_ID") or "").strip() or None
        cur.execute("INSERT INTO alcovedb_2024.leave_applications (emp_code, start_date, end_date, total_days, "
                    "reason, status, submitted_date, approve_emp_code) VALUES (%s,%s,%s,%s,%s,'Pending',NOW(),%s)",
                    (actor, f, t, (t - f).days + 1, p["reason"], rm))
        intrasite_id = cur.lastrowid
    msg = (f"Leave applied: {ltype['name']}, {charged:g} day(s) from {f:%d %b %Y}. "
           f"Waiting for {approver['name']}'s approval (HRMS request #{req_id}).")
    asked = start_handover(actor, f, t, req_id, intrasite_id)
    return msg + (" " + asked if asked else "")


# ═══════════════════════════════════════════════════════════════════════════
#  TASK HANDOVER  (HOD decides who covers; checklist + delegations + tickets)
# ═══════════════════════════════════════════════════════════════════════════
def _handover_items(code, f, t):
    a, b = f"{f:%Y-%m-%d} 00:00:00", f"{t:%Y-%m-%d} 23:59:59"
    items = []
    for r in tasks._q(f"SELECT id, task_name, dates FROM alcove_checklist.checklist_data "
                      f"WHERE EMP_ID = '{code}' AND dates BETWEEN '{a}' AND '{b}' AND actual_date IS NULL "
                      f"ORDER BY dates", limit=300):
        items.append({"kind": "checklist", "id": r["id"], "task": r.get("task_name"), "due": str(r.get("dates"))})
    for r in tasks._q(f"SELECT d.id, d.task_id, d.task_name, {tasks._DELEG_PLAN} AS planned "
                      f"FROM alcovedb_2024.delegation_tasks d JOIN (SELECT MAX(id) AS mid FROM "
                      f"alcovedb_2024.delegation_tasks WHERE emp_code = '{code}' GROUP BY task_id) L ON L.mid = d.id "
                      f"WHERE d.status NOT IN ('Complete','Cancel') AND {tasks._DELEG_PLAN} <= '{b}' "
                      f"ORDER BY planned", limit=200):
        items.append({"kind": "delegation", "id": r["id"], "task_id": r["task_id"], "task": r.get("task_name"),
                      "due": str(r.get("planned"))})
    for r in tasks._q(f"SELECT s.id, s.task_name, s.raiser_emp_code, {tasks._ST_PLAN} AS planned "
                      f"FROM alcovedb_2024.support_tickets s WHERE s.solver_emp_code = '{code}' "
                      f"AND s.status IS NOT NULL AND s.status NOT IN ('Complete','Cancel') "
                      f"AND {tasks._ST_PLAN} <= '{b}' ORDER BY planned", limit=200):
        items.append({"kind": "ticket", "id": r["id"], "task": r.get("task_name"), "due": str(r.get("planned")),
                      "raiser": r.get("raiser_emp_code")})
    return items


def start_handover(code, f, t, req_id, intrasite_id):
    """Message the applicant's HOD with the open work and remember the
    question until they answer (kv handover.<hod phone>)."""
    me = employee(code)
    hod = employee(me["hod"]) if me and me.get("hod") and me["hod"] != code else None
    if not hod or not hod.get("wa"):
        return "No HOD with a WhatsApp number is recorded for you, so no handover was requested."
    items = _handover_items(code, f, t)
    if not items:
        return "You have no open checklist, delegation or ticket in that period, so nothing to hand over."
    hid = f"H{req_id}"
    pend = store.get("handover." + hod["wa"]) or []
    pend = [h for h in pend if h["id"] != hid] + [{
        "id": hid, "applicant": code, "applicant_name": me["name"], "from": f.isoformat(), "to": t.isoformat(),
        "people_req": req_id, "intrasite_leave": intrasite_id, "items": items, "at": time.time()}]
    store.put("handover." + hod["wa"], pend)
    counts = {k: sum(1 for i in items if i["kind"] == k) for k in ("checklist", "delegation", "ticket")}
    lines = [f"*Leave handover needed* ({hid})",
             f"{me['name']} ({code}) applied for leave {f:%d %b} – {t:%d %b %Y}.",
             "Open work in that period: " + ", ".join(f"{n} {k}{'s' if n != 1 else ''}"
                                                       for k, n in counts.items() if n) + "."]
    lines += [f"• [{i['kind']}] {i['task']} (due {i['due'][:16]})" for i in items[:12]]
    if len(items) > 12:
        lines.append(f"…and {len(items) - 12} more.")
    lines.append("Reply with the name or code of who should take these over, or 'skip'.")
    notify(hod, "\n".join(lines), f"ea-handover-{hid}")
    return f"Your HOD {hod['name']} has been asked who takes over {len(items)} open item(s)."


def handovers_for(phone):
    return [{"id": h["id"], "applicant": f"{h['applicant_name']} ({h['applicant']})",
             "leave": f"{h['from']} to {h['to']}", "items": len(h["items"])}
            for h in (store.get("handover." + phone) or [])]


def prepare_handover(scope, phone, handover_id, to_who, kinds=None):
    pend = {h["id"]: h for h in (store.get("handover." + phone) or [])}
    h = pend.get((handover_id or "").strip().upper())
    if not h:
        raise tasks.ScopeError("There is no open handover request with that id for you.")
    kinds = set(kinds or ("checklist", "delegation", "ticket"))
    items = [i for i in h["items"] if i["kind"] in kinds]
    if (to_who or "").strip().lower() in ("skip", "none", "no one", "nobody"):
        params = {"handover_id": h["id"], "skip": True}
        return propose(phone, "handover", params,
                       f"Skip the handover for {h['applicant_name']}'s leave (nothing is transferred).",
                       scope.me["emp_code"])
    to = find_one(to_who)
    if to["code"] == h["applicant"]:
        raise tasks.ScopeError("That is the person going on leave. Name someone else.")
    params = {"handover_id": h["id"], "to": to["code"], "kinds": sorted(kinds)}
    summary = (f"Hand over {h['applicant_name']}'s work ({h['from']} to {h['to']}) to {to['name']} ({to['code']}):\n"
               + "\n".join(f"• {k}: {sum(1 for i in items if i['kind'] == k)}" for k in sorted(kinds)))
    return propose(phone, "handover", params, summary, scope.me["emp_code"])


def _exec_handover(p, actor, phone):
    pend = store.get("handover." + phone) or []
    h = next((x for x in pend if x["id"] == p["handover_id"]), None)
    if not h:
        raise writes.WriteError("That handover request is no longer open.")
    if p.get("skip"):
        store.put("handover." + phone, [x for x in pend if x["id"] != h["id"]])
        return f"OK, no handover for {h['applicant_name']}'s leave."
    to = employee(p["to"])
    if not to:
        raise writes.WriteError("That person is no longer active.")
    hod_name = (employee(actor) or {}).get("name") or actor
    note = f"On leave: {h['applicant_name']} - {h['applicant']}, transferred to {to['name']} - {to['code']}"
    items = [i for i in h["items"] if i["kind"] in set(p["kinds"])]
    done = {"checklist": 0, "delegation": 0, "ticket": 0}
    with writes.tx() as cur:
        for i in items:
            if i["kind"] == "checklist":
                done["checklist"] += cur.execute(
                    "UPDATE alcove_checklist.checklist_data SET EMP_ID = %s, remarks = %s "
                    "WHERE id = %s AND EMP_ID = %s AND actual_date IS NULL", (to["code"], note, i["id"], h["applicant"]))
            elif i["kind"] == "delegation":
                done["delegation"] += cur.execute(
                    "UPDATE alcovedb_2024.delegation_tasks SET emp_code = %s, designation = %s, department = %s, "
                    "remarks = CONCAT_WS(' | ', NULLIF(remarks,''), %s) "
                    "WHERE id = %s AND emp_code = %s AND status NOT IN ('Complete','Cancel')",
                    (to["code"], to["designation"], to["department"], note, i["id"], h["applicant"]))
            elif i["kind"] == "ticket":
                n = cur.execute("UPDATE alcovedb_2024.support_tickets SET solver_emp_code = %s "
                                "WHERE id = %s AND solver_emp_code = %s AND status NOT IN ('Complete','Cancel')",
                                (to["code"], i["id"], h["applicant"]))
                if n:
                    cur.execute("INSERT INTO alcovedb_2024.ticket_solver_log (ticket_id, raiser_emp_code, "
                                "old_solver_emp_code, new_solver_emp_code, changed_by_emp_code) "
                                "VALUES (%s,%s,%s,%s,%s)",
                                (i["id"], i.get("raiser"), h["applicant"], to["code"], actor))
                done["ticket"] += n
        cur.execute("UPDATE people.leave_request SET handover_to = %s, handover_note = %s WHERE req_id = %s",
                    (to["code"], f"Set by HOD {hod_name} via WhatsApp: {sum(done.values())} item(s)",
                     h["people_req"]))
    store.put("handover." + phone, [x for x in pend if x["id"] != h["id"]])
    moved = [i for i in items]
    lines = [f"*Work handed over to you*", f"{h['applicant_name']} is on leave {h['from']} to {h['to']}. "
             f"{hod_name} has assigned you:"] + [f"• [{i['kind']}] {i['task']} (due {i['due'][:16]})"
                                                for i in moved[:15]]
    if len(moved) > 15:
        lines.append(f"…and {len(moved) - 15} more.")
    notify(to, "\n".join(lines), f"ea-ho-to-{h['id']}")
    notify(h["applicant"], f"Your work during leave ({h['from']} to {h['to']}) is handed over to "
                           f"{to['name']} by {hod_name}.", f"ea-ho-app-{h['id']}")
    return (f"Handed over to {to['name']}: {done['checklist']} checklist, {done['delegation']} delegation(s), "
            f"{done['ticket']} ticket(s). Both have been informed.")


# ── run a confirmed action ──────────────────────────────────────────────────
def execute(phone, dry_run=False):
    p = pending(phone)
    if not p:
        return None
    clear(phone)
    if dry_run:
        return f"(Test page: this would now be saved.)\n{p['summary']}"
    actor, prm = p["actor"], p["params"]
    try:
        if p["action"] == "delegation":
            return _exec_delegation(prm, actor)
        if p["action"] == "ticket":
            return _exec_ticket(prm, actor)
        if p["action"] == "fms_raise":
            return _exec_fms_raise(prm, actor, phone)
        if p["action"] == "fms_submit":
            return _exec_fms_submit(prm, actor, phone)
        if p["action"] == "leave":
            return _exec_leave(prm, actor)
        if p["action"] == "handover":
            return _exec_handover(prm, actor, phone)
    except tasks.ScopeError as exc:
        return f"Not saved: {exc}"
    except writes.WriteError as exc:
        return f"Not saved: {exc}"
    except Exception as exc:  # noqa: BLE001
        log.exception("action %s failed", p["action"])
        return f"Not saved: something went wrong ({str(exc)[:150]}). Please try again or use the portal."
    return None
