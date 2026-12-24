"""
Me and my team: "Ami ke?", "What is my employer id", "Do you know who all
exactly report to me?", "Atriz roy number ki?".

team_whoami     the asker's own card: code (+ other codes), name, designation,
                department, company, location, HOD, reporting doer, reporting
                manager, and what the bot lets them see (role).
team_reportees  who reports to me (or to a person I may see): HOD_ID,
                Reporting_DOER_id and Reporting_Manager_ID links, down to
                `depth` levels. The root must be inside the asker's scope
                (tasks.resolve_people: self, HOD team, doers, director / EA
                team; full access: anyone). Each person is marked whether
                the asker may ask about their TASKS (scope.allows): the EM
                Report's one-level scope (tasks.scope_for) is unchanged.
team_directory  a colleague's work contact: designation, department, company,
                location, HOD, and the OFFICIAL mobile and e-mail only.

Official vs personal columns of alcovedb_2024.employee_master
(New Intrasite V2/APP.py):
  official  Mobile_Official   (APP.py:11706-11716 wa_col, owner 11-Dec-2026
                               "All Mapping to Official Number"; :23184
                               "Phone / mail shown are the OFFICIAL ones only
                               (Mobile_Official, Email_ID_Official)")
            Email_ID_Official (APP.py:38260 'Email (Official)'; login mail)
  personal  Contact_number    (APP.py:1141: the employee's own mobile, where
                               the sign-in OTP goes), Whatsapp,
            Email_ID_Personal (APP.py:38261 'Email (Personal)'),
            Date_of_Birth, addresses, Emergency_*, AADHARCARD, PAN_CARD, UAN,
            ESI*, Nominee_Name, Blood_Group ... (APP.py:14172-14178)
Only the official two are read here; when Mobile_Official is blank the answer
says so and never falls back to a personal number.
"""

import re

import tasks

NAME = "my_team"
MAX_DEPTH = 3
_SAFE = re.compile(r"[^A-Za-z .]")
_ACTIVE = "UPPER(TRIM(COALESCE(e.STATUS,''))) <> 'INACTIVE'"
_C = "COLLATE utf8mb4_general_ci"

PROMPT = ("- Who am I / my employee id ('Ami ke?', 'mera code kya hai'): team_whoami. Who reports to me / "
          "to a person: team_reportees (depth 1 = direct; 'under me / everyone below' = 2 or 3). A "
          "colleague's phone number or e-mail ('Atriz Roy number ki?'): team_directory, which gives the "
          "OFFICIAL mobile and e-mail only; if it has none, say there is no official number on record "
          "(never give a personal number) - except to a FULL-ACCESS asker, who may have anyone's personal "
          "number, e-mail and other personal fields: read them with data_query on "
          "alcovedb_2024.employee_master (Contact_number, Whatsapp, Email_ID_Personal, ...).")

TOOLS = [
    {"name": "team_whoami",
     "description": "The asker's own employee card: employee code (and other codes they hold), name, "
                    "designation, department, company, location, HOD, reporting doer, reporting manager, "
                    "and their access role in this bot.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "team_reportees",
     "description": "Who reports to the asker (or to a named person the asker may see): people whose HOD, "
                    "reporting doer or reporting manager they are, down to `depth` levels; with designation, "
                    "department, how they report, and whether the asker may ask about their tasks.",
     "input_schema": {"type": "object", "properties": {
         "who": {"type": "string", "description": "'me' (default), an employee code or part of a name."},
         "depth": {"type": "integer", "minimum": 1, "maximum": MAX_DEPTH, "description": "1 = direct reports."}},
         "additionalProperties": False}},
    {"name": "team_directory",
     "description": "Work contact of a colleague by name or code: designation, department, company, "
                    "location, HOD, OFFICIAL mobile and OFFICIAL e-mail (personal ones: full access only, via data_query).",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}},
                      "required": ["name"], "additionalProperties": False}},
]


def _s(v):
    v = v.strip() if isinstance(v, str) else v
    return None if v in (None, "", "None") else v


def whoami(scope):
    me = scope.me
    rows = tasks._q(
        "SELECT e.Emp_Code, e.Person_Accountable AS name, e.Designation, e.Department, e.Company, e.Location, "
        "UPPER(TRIM(e.HOD_ID)) AS hod_code, alcovedb_2024.emp_name(e.HOD_ID) AS hod, "
        "UPPER(TRIM(e.Reporting_DOER_id)) AS rdoer_code, alcovedb_2024.emp_name(e.Reporting_DOER_id) AS rdoer, "
        "UPPER(TRIM(e.Reporting_Manager_ID)) AS rm_code, alcovedb_2024.emp_name(e.Reporting_Manager_ID) AS rm "
        f"FROM alcovedb_2024.Employee_Master e WHERE e.Emp_Code = '{tasks._code(me['emp_code'])}'", limit=1)
    r = rows[0] if rows else {}

    def person(code, name):
        code, name = _s(code), _s(name)
        return f"{name} ({code})" if code and name else code

    out = {"emp_code": me["emp_code"], "name": _s(r.get("name")) or me.get("name"),
           "designation": _s(r.get("Designation")) or me.get("designation"),
           "department": _s(r.get("Department")) or me.get("department"),
           "company": _s(r.get("Company")), "location": _s(r.get("Location")),
           "hod": person(r.get("hod_code"), r.get("hod")),
           "reporting_doer": person(r.get("rdoer_code"), r.get("rdoer")),
           "reporting_manager": person(r.get("rm_code"), r.get("rm")),
           "bot_access": scope.role,
           "people_they_may_ask_about": "anyone" if scope.all_access else len(scope.codes - {me["emp_code"]})}
    if me.get("aliases"):
        out["other_codes"] = list(me["aliases"])
    return {k: v for k, v in out.items() if v not in (None, "")}


def _root(scope, who):
    w = (who or "me").strip()
    if w.lower() in ("", "me", "self", "myself", "i"):
        return sorted({scope.me["emp_code"], *scope.me.get("aliases", [])}), scope.me.get("name")
    codes = tasks.resolve_people(scope, w)          # refuses anyone outside the asker's scope
    if len(codes) > 1:
        names = tasks.names_for(codes[:8])
        uniq = {re.sub(r"\s+", " ", (names.get(c) or "").lower()) for c in codes}
        if len(uniq) > 1:                            # one person may hold several codes
            raise tasks.ScopeError("More than one person matches: " + ", ".join(
                f"{names.get(c, c)} ({c})" for c in codes[:8]) + ". Which one?")
        return codes, names.get(codes[0])
    return codes, tasks.names_for(codes).get(codes[0], codes[0])


def reportees(scope, who="me", depth=1):
    depth = max(1, min(int(depth or 1), MAX_DEPTH))
    roots, root_name = _root(scope, who)
    seen = set(roots)
    level, out, names = list(roots), [], {}
    for lvl in range(1, depth + 1):
        if not level:
            break
        lst = tasks._in_list(level)
        rows = tasks._q(
            "SELECT e.Emp_Code, e.Person_Accountable AS name, e.Designation, e.Department, "
            "UPPER(TRIM(e.HOD_ID)) AS hod, UPPER(TRIM(e.Reporting_DOER_id)) AS rdoer, "
            "UPPER(TRIM(e.Reporting_Manager_ID)) AS rm FROM alcovedb_2024.Employee_Master e "
            f"WHERE {_ACTIVE} AND (UPPER(TRIM(e.HOD_ID)) {_C} IN ({lst}) "
            f"OR UPPER(TRIM(e.Reporting_DOER_id)) {_C} IN ({lst}) "
            f"OR UPPER(TRIM(e.Reporting_Manager_ID)) {_C} IN ({lst})) ORDER BY e.Person_Accountable",
            limit=2000)
        nxt, under = [], set(level)
        for r in rows:
            code = str(r.get("Emp_Code") or "").strip().upper()
            if not tasks._CODE_RE.match(code) or code in seen:
                continue
            seen.add(code)
            nxt.append(code)
            how = [lab for lab, k in (("HOD", "hod"), ("reporting doer", "rdoer"), ("reporting manager", "rm"))
                   if r.get(k) in under]
            boss = next((r.get(k) for k in ("hod", "rdoer", "rm") if r.get(k) in under), None)
            names[code] = (r.get("name") or "").strip()
            out.append({"level": lvl, "emp_code": code, "name": names[code],
                        "designation": _s(r.get("Designation")), "department": _s(r.get("Department")),
                        "reports_via": ", ".join(how), "_boss": boss,
                        "tasks_visible": scope.allows(code)})
        level = nxt
    for p in out:
        b = p.pop("_boss")
        if p["level"] > 1 and b:
            p["under"] = names.get(b) or b
    out =[{k: v for k, v in p.items() if v is not None} for p in out]
    res = {"of": root_name, "depth": depth, "count": len(out), "direct": sum(p["level"] == 1 for p in out),
           "people": out[:150]}
    if len(out) > 150:
        res["note"] = f"Showing 150 of {len(out)}."
    if not scope.all_access and any(not p["tasks_visible"] for p in out):
        res["note_tasks"] = ("tasks_visible=false: the bot shows tasks one level down only (EM Report "
                             "scope); their names are listed, not their tasks.")
    return res


def directory(name):
    q = (name or "").strip()
    up = q.upper()
    if tasks._CODE_RE.match(up):
        where = f"e.Emp_Code = '{up}'"
    else:
        words = [w for w in _SAFE.sub(" ", q).split() if w]
        if not words or sum(len(w) for w in words) < 3:
            raise tasks.ScopeError("Give at least three letters of the name, or the employee code.")
        where = "e.Person_Accountable LIKE '%" + "%".join(words) + "%'"
    rows = tasks._q(
        "SELECT e.Emp_Code, e.Person_Accountable AS name, e.Designation, e.Department, e.Company, e.Location, "
        "e.Mobile_Official AS official_mobile, e.Email_ID_Official AS official_email, "
        "alcovedb_2024.emp_name(e.HOD_ID) AS hod "
        f"FROM alcovedb_2024.Employee_Master e WHERE {_ACTIVE} AND {where} ORDER BY e.Person_Accountable",
        limit=11)
    people = []
    for r in rows[:10]:
        p = {"emp_code": str(r.get("Emp_Code") or "").strip().upper(), "name": _s(r.get("name")),
             "designation": _s(r.get("Designation")), "department": _s(r.get("Department")),
             "company": _s(r.get("Company")), "location": _s(r.get("Location")), "hod": _s(r.get("hod")),
             "official_mobile": _s(r.get("official_mobile")), "official_email": _s(r.get("official_email"))}
        if not p["official_mobile"]:
            p["official_mobile"] = None
            p["note"] = "No official mobile on record (personal numbers are not shared)."
        people.append({k: v for k, v in p.items() if v is not None or k == "official_mobile"})
    if not people:
        raise tasks.ScopeError(f"No active employee matches '{q}'.")
    return {"people": people, **({"note": "More match; give more of the name."} if len(rows) > 10 else {})}


def run(scope, phone, name, args, state):
    if name == "team_whoami":
        return whoami(scope)
    if name == "team_reportees":
        return reportees(scope, args.get("who") or "me", args.get("depth") or 1)
    if name == "team_directory":
        return directory(args.get("name"))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
