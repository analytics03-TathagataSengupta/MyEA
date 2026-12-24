"""
Task data for the bot, read either directly from MySQL (db_direct, read-only
session) or through alcove_mcp_server (mcp_client.run_query): see _q().

ACCESS MODEL: who is asking comes only from the WhatsApp sender's number,
never from the model or the message text.

  * The sender's number is matched to ONE active employee in
    Employee_Master (Whatsapp, else Contact_number), or to an admin-set
    override (store.phone_overrides).
  * INACTIVE employees and numbers not in Employee_Master are ignored.
  * What they may see follows the EM Report (access.py): full access for
    FULL_ACCESS_CODES / ADMIN_PHONES; otherwise self + HOD team + their
    doers + (director / EA) the director's codes and doers, one level.

Every function here takes that scope and only ever queries codes inside it.
The model chooses WHICH of those people and WHAT period, never the scope.

run_query has no parameter binding, so values are put into the SQL as
literals, and only values this module produced or validated itself:
employee codes matching [A-Z]{2}[0-9]{6}, dates it formatted, digit-only
phone fragments. Nothing the model or the asker typed reaches SQL as text.

Task sources (the EM Report's own definitions, New Intrasite V2/APP.py):
  Checklist   alcove_checklist.checklist_data  Action 'On Time'|'Delayed'|NULL
  Delegation  alcovedb_2024.delegation_tasks   latest row per task_id, no 'Cancel'
  Ticket      alcovedb_2024.support_tickets    on the solver, no 'Cancel'
  FMS steps   <each FMS schema>.tasks          Master Pending dashboard rules
  EM score    the three above per finished Mon-Sun week, + em_report_score
"""

import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import access
import config
import db_direct
import mcp_client
import store

TZ = ZoneInfo(config.TIMEZONE)
EM_START = date(2026, 4, 1)           # the EM Report never scans earlier
_CODE_RE = re.compile(r"^[A-Z]{2}[0-9]{6}$")
_COLL = "COLLATE utf8mb4_general_ci"
MAX_TASK_ROWS = 400
SOURCES = ("checklist", "delegation", "ticket", "bill")


class ScopeError(Exception):
    """The asker asked about someone outside what they may see."""


def now():
    return datetime.now(TZ).replace(tzinfo=None)


def _code(c):
    c = (c or "").strip().upper()
    if not _CODE_RE.match(c):
        raise ValueError(f"not an employee code: {c!r}")
    return c


def _in_list(codes):
    return ",".join(f"'{_code(c)}'" for c in codes)


_direct_down_until = [0.0]


def _q(sql, database="alcovedb_2024", limit=MAX_TASK_ROWS):
    """One read-only SELECT on the configured data source. Every query here
    names its schema explicitly, so both paths run the same text."""
    sql = " ".join(sql.split())
    src = config.DATA_SOURCE
    if src in ("auto", "mysql") and db_direct.configured() and time.time() >= _direct_down_until[0]:
        try:
            return db_direct.query(sql, limit=limit)
        except db_direct.DirectDBError:
            if src == "mysql":
                raise
            # Unreachable (off VPN?): use the MCP server for the next minute.
            _direct_down_until[0] = time.time() + 60
    if src == "mysql":
        raise db_direct.DirectDBError("DATA_SOURCE=mysql but MySQL is not configured.")
    return mcp_client.run_query(sql, database=database, limit=limit)


def data_source_label():
    if config.DATA_SOURCE != "mcp" and db_direct.configured() and time.time() >= _direct_down_until[0]:
        ok, _ = db_direct.ping()
        if ok:
            return "MySQL (direct, read-only)"
        _direct_down_until[0] = time.time() + 60
    return "alcove_mcp_server"


# ── who is asking ───────────────────────────────────────────────────────────
def _phone_digits(phone):
    d = re.sub(r"\D", "", phone or "")
    return d[-10:] if len(d) >= 10 else None


# Inactive employees (left the company) are ignored everywhere: as askers,
# in team lists and in name search. Matched like the intrasite does
# (anything not INACTIVE is current), tolerant of case and stray spaces.
_ACTIVE = "UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE'"

_EMP_COLS = ("Emp_Code, Person_Accountable AS name, Designation, Department, "
             "HOD_ID, Reporting_DOER_id, STATUS")


def identify(phone):
    """The employee behind a WhatsApp number, or None (the bot then ignores
    the message). Several active rows under the SAME name are one person
    holding several codes (directors do, e.g. Yashaswi Shroff has three):
    the preferred code is used and the others become aliases. Rows under
    different names are a data error: {'ambiguous': True, ...}."""
    override = store.override_for(phone)
    if override:
        rows = _q(f"SELECT {_EMP_COLS} FROM alcovedb_2024.Employee_Master "
                  f"WHERE Emp_Code = '{_code(override)}' AND UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE'", limit=1)
        return _person(rows[0]) if rows else None

    ten = _phone_digits(phone)
    if not ten:
        return None
    rows = _q(f"SELECT {_EMP_COLS} FROM alcovedb_2024.Employee_Master "
              f"WHERE UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE' "
              f"AND (Whatsapp LIKE '%{ten}%' OR Contact_number LIKE '%{ten}%' OR Mobile_Official LIKE '%{ten}%')", limit=10)
    people = {}
    for r in rows:
        try:
            people[_code(r.get("Emp_Code"))] = r
        except ValueError:
            continue
    if not people:
        return None
    names = {re.sub(r"\s+", " ", (r.get("name") or "").strip().lower()) for r in people.values()}
    if len(people) > 1 and len(names) > 1:
        return {"ambiguous": True, "candidates": sorted(people)}
    codes = sorted(people)
    preferred = next((c for c in codes if c in access.full_access_codes()), None) \
        or next((c for c in codes if c in access.PC_DIRECTORS or c in access.PC_DIRECTOR_EAS), None) \
        or codes[0]
    person = _person(people[preferred])
    person["aliases"] = [c for c in codes if c != preferred]
    return person


def _person(r):
    return {"emp_code": _code(r.get("Emp_Code")), "name": (r.get("name") or "").strip(),
            "designation": (r.get("Designation") or "").strip(),
            "department": (r.get("Department") or "").strip(), "aliases": []}


class Scope:
    """What one asker may see (access.py). all_access: every employee and the
    free-form data tools; otherwise exactly `codes`."""

    def __init__(self, me, codes, all_access=False, is_hod=False, is_rdoer=False,
                 is_director=False, is_ea=False):
        self.me = me                    # person dict
        self.codes = set(codes)
        self.all_access = all_access
        self.is_hod, self.is_rdoer = is_hod, is_rdoer
        self.is_director, self.is_ea = is_director, is_ea
        self.is_hr = False              # HR Dept: personal data of every employee (employee_record)
        self.personal_all = all_access  # may see other people's personal fields (False for PCs)
        self.phone = ""                 # asker's digits (set by scope_for)

    def allows(self, code):
        return self.all_access or code in self.codes

    @property
    def role(self):
        return access.role_label(self)


def _codes_where(where):
    rows = _q(f"SELECT Emp_Code FROM alcovedb_2024.Employee_Master WHERE UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE' AND {where}",
              limit=3000)
    out = set()
    for r in rows:
        try:
            out.add(_code(r.get("Emp_Code")))
        except ValueError:
            pass
    return out


def scope_for(person, phone):
    """Owner, 24-Dec-2026: full access for directors, EAs and the named few
    (access.py); otherwise self (+ own other codes) + HOD_ID = me."""
    digits = re.sub(r"\D", "", phone or "")
    mine = {person["emp_code"], *person.get("aliases", [])}
    if access.is_full_access(mine, digits):
        s = Scope(person, mine, all_access=True)
        s.phone = digits
        return s
    if access.is_pc(mine):
        # Process Coordinators: all data and tasks, no one else's personal fields.
        s = Scope(person, mine, all_access=True)
        s.personal_all = False
        s.is_hr = bool(access.HR_DEPT.search(person.get("department") or ""))
        s.phone = digits
        return s
    lst = _in_list(mine)
    # Owner, 24-Dec-2026: an HOD sees their team; everyone else only themselves.
    hod_team = _codes_where(f"UPPER(TRIM(HOD_ID)) {_COLL} IN ({lst})") - mine
    s = Scope(person, mine | hod_team, all_access=False, is_hod=bool(hod_team))
    # Owner, 24-Dec-2026: "HR will have all employees personal data access".
    s.is_hr = bool(access.HR_DEPT.search(person.get("department") or ""))
    s.phone = digits
    return s


# ── people ──────────────────────────────────────────────────────────────────
def team(scope):
    if scope.all_access:
        return [{"emp_code": scope.me["emp_code"], "name": scope.me["name"],
                 "note": "Full access: ask about any employee by name or code, or any data."}]
    rows = _q(f"SELECT Emp_Code, Person_Accountable AS name, Designation, Department, HOD_ID, "
              f"Reporting_DOER_id FROM alcovedb_2024.Employee_Master "
              f"WHERE Emp_Code IN ({_in_list(scope.codes)}) AND {_ACTIVE} ORDER BY Person_Accountable", limit=3000)
    mine = {scope.me["emp_code"], *scope.me.get("aliases", [])}
    out = []
    for r in rows:
        code = r["Emp_Code"].strip().upper()
        why = ("you" if code in mine else
               "your team (HOD)")
        out.append({"emp_code": code, "name": (r.get("name") or "").strip(),
                    "designation": r.get("Designation"), "department": r.get("Department"), "why": why})
    return out


def resolve_people(scope, who):
    """Turns the model's 'who' into employee codes inside the scope.
    who: 'me' | 'team' | an employee code | part of a name."""
    w = (who or "me").strip()
    if w.lower() in ("", "me", "self", "myself"):
        return sorted({scope.me["emp_code"], *scope.me.get("aliases", [])})
    if w.lower() in ("team", "my team", "all", "everyone"):
        if scope.all_access:
            raise ScopeError("Full access has no team of its own: name a person, a code, or use the "
                             "data tools for a department or the whole company.")
        return sorted(scope.codes)
    up = w.upper()
    if _CODE_RE.match(up):
        if not scope.allows(up):
            raise ScopeError(f"{up} is not you or someone reporting to you.")
        return [up]
    # A name: letters, spaces, dots only; searched inside the scope, or the
    # whole roster for admins. The pattern is rebuilt from safe characters.
    name = re.sub(r"[^A-Za-z .]", "", w).strip()
    if len(name) < 3:
        raise ScopeError("Please give at least three letters of the name, or the employee code.")
    like = "%" + "%".join(name.split()) + "%"
    where = "" if scope.all_access else f"AND Emp_Code IN ({_in_list(scope.codes)})"
    rows = _q(f"SELECT Emp_Code, Person_Accountable AS name FROM alcovedb_2024.Employee_Master "
              f"WHERE UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE' AND Person_Accountable LIKE '{like}' {where}", limit=20)
    codes = sorted({r["Emp_Code"].strip().upper() for r in rows if _CODE_RE.match(r["Emp_Code"].strip().upper())})
    if not codes:
        raise ScopeError(f"No one called '{name}' is you or reports to you."
                         if not scope.all_access else f"No active employee matches '{name}'.")
    return codes


def names_for(codes):
    if not codes:
        return {}
    rows = _q(f"SELECT Emp_Code, Person_Accountable AS name FROM alcovedb_2024.Employee_Master "
              f"WHERE Emp_Code IN ({_in_list(codes)})", limit=len(codes) + 5)
    return {r["Emp_Code"].strip().upper(): (r.get("name") or "").strip() for r in rows}


# ── periods ─────────────────────────────────────────────────────────────────
def period_range(period, date_from=None, date_to=None):
    """(first_day, last_day, label). Weeks are Mon–Sun like the EM Report."""
    today = now().date()
    p = (period or "today").lower()
    if p == "today":
        a = b = today
    elif p == "yesterday":
        a = b = today - timedelta(days=1)
    elif p == "tomorrow":
        a = b = today + timedelta(days=1)
    elif p == "this_week":
        a = today - timedelta(days=today.weekday()); b = a + timedelta(days=6)
    elif p == "last_week":
        a = today - timedelta(days=today.weekday() + 7); b = a + timedelta(days=6)
    elif p == "next_week":
        a = today - timedelta(days=today.weekday()) + timedelta(days=7); b = a + timedelta(days=6)
    elif p == "this_month":
        a = today.replace(day=1)
        b = (a.replace(year=a.year + 1, month=1) if a.month == 12 else a.replace(month=a.month + 1)) - timedelta(days=1)
    elif p == "last_month":
        b = today.replace(day=1) - timedelta(days=1); a = b.replace(day=1)
    elif p == "range":
        a = date.fromisoformat(str(date_from)); b = date.fromisoformat(str(date_to or date_from))
        if b < a:
            a, b = b, a
        if (b - a).days > 92:
            raise ScopeError("Please ask for at most three months at a time.")
    else:
        raise ScopeError(f"Unknown period '{period}'.")
    a = max(a, EM_START)
    return a, b, f"{a:%d %b %Y}" + ("" if a == b else f" – {b:%d %b %Y}")


def _d(x):
    """MySQL datetimes arrive as strings over MCP; normalise to datetime."""
    if x in (None, "", "None"):
        return None
    if isinstance(x, datetime):
        return x
    s = str(x).replace("T", " ").split(".")[0]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%a, %d %b %Y %H:%M:%S GMT"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _fmt(dt):
    return dt.strftime("%d %b %H:%M") if dt else None


# ── task fetchers ───────────────────────────────────────────────────────────
def _checklist(codes, a, b):
    rows = _q(f"""
        SELECT c.id, UPPER(TRIM(c.EMP_ID)) AS emp, c.task_name, c.frequency,
               c.dates AS planned, c.actual_date AS actual, c.Action AS action, c.Delay AS delay
          FROM alcove_checklist.checklist_data c
         WHERE UPPER(TRIM(c.EMP_ID)) IN ({_in_list(codes)})
           AND c.dates >= '{a:%Y-%m-%d} 00:00:00' AND c.dates <= '{b:%Y-%m-%d} 23:59:59'
         ORDER BY c.dates
    """, database="alcove_checklist")
    out = []
    for r in rows:
        act = (r.get("action") or "").strip()
        out.append({"source": "Checklist", "id": r.get("id"), "emp": r.get("emp"),
                    "task": r.get("task_name"), "frequency": (r.get("frequency") or "").strip(),
                    "planned": _d(r.get("planned")), "actual": _d(r.get("actual")),
                    "done": act in ("On Time", "Delayed"), "late": act == "Delayed",
                    "delay": (r.get("delay") or "") if act == "Delayed" else ""})
    return out


# ── Bills (Master Pending & Complete dashboard sources "ERP Bill" and
# "Billing Data", APP.py PC_ERP_BILL_PENDING / _mcd "ERP Bill" query) ──
# bill_erp_data.task_updates holds one row per hand-off of an ERP token or a
# BWMS bill (transaction_id >= 7e15 = BWMS; its bill number is in
# token_description). The doer is actual_emp_code, the deadline planned_time,
# the completion actual_time. Godown only files the paper bill, so it never
# counts. A pending ERP row counts only while the latest ERP fetch still
# returned it with Status 'Pending'; a BWMS row while fetched_at is set.
BWMS_BASE = 7000000000000000
BILL_FRESH = ("(t.fetched_at IS NOT NULL AND (t.transaction_id >= 7000000000000000 OR t.fetched_at >= "
              "(SELECT MAX(x.fetched_at) FROM bill_erp_data.task_updates x "
              "WHERE x.transaction_id < 7000000000000000) - INTERVAL 15 MINUTE))")
BILL_NOT_GODOWN = "COALESCE(t.to_user_category, '') <> 'Godown'"
BILL_PENDING = ("t.is_view = 1 AND t.actual_time IS NULL AND " + BILL_NOT_GODOWN + " AND " + BILL_FRESH +
                " AND (t.transaction_id >= 7000000000000000 OR t.status_description = 'Pending')")
BILL_NAME = "COALESCE(NULLIF(TRIM(t.token_name), ''), NULLIF(TRIM(t.token_type), ''))"
# The bill number people quote (ERP "Token_Desc", e.g. 26-27/548) is stored
# with trailing line breaks; the BWMS bill number is token_description too.
BILL_DESC = "TRIM(REPLACE(REPLACE(t.token_description, CHAR(10), ''), CHAR(13), ''))"
# One bill = one ERP token id, or one BWMS bill number.
BILL_KEY = f"IF(t.transaction_id >= 7000000000000000, {BILL_DESC}, CAST(t.token_id AS CHAR))"
BILL_NO = (f"IF(t.transaction_id >= 7000000000000000, {BILL_DESC}, "
           f"CONCAT_WS(' / token ', NULLIF({BILL_DESC}, ''), t.token_id))")


def bill_group(transaction_id):
    try:
        return "Billing Data" if int(str(transaction_id)) >= BWMS_BASE else "ERP Bill"
    except ValueError:
        return "ERP Bill"


def _bills(codes, a, b, open_carry):
    win = f"t.planned_time BETWEEN '{a:%Y-%m-%d} 00:00:00' AND '{b:%Y-%m-%d} 23:59:59'"
    pend_win = (f"({win} OR t.planned_time < '{a:%Y-%m-%d} 00:00:00')" if open_carry else win)
    rows = _q(f"""
        SELECT t.transaction_id, UPPER(TRIM({_txt('t.actual_emp_code')})) AS emp,
               {_txt(BILL_NAME)} AS task, {_txt(BILL_NO)} AS bill_no,
               {_txt('t.to_user_category')} AS stage, {_txt('t.project')} AS project,
               t.planned_time AS planned, t.actual_time AS actual
          FROM bill_erp_data.task_updates t
         WHERE {_txt('t.actual_emp_code')} IN ({_in_list(codes)})
           AND ((t.actual_time IS NOT NULL AND t.is_view = 1 AND {BILL_NOT_GODOWN} AND {win})
                OR ({BILL_PENDING} AND {pend_win}))
         ORDER BY t.planned_time
    """, database="bill_erp_data")
    out = []
    for r in rows:
        planned, actual = _d(r.get("planned")), _d(r.get("actual"))
        done = actual is not None
        out.append({"source": bill_group(r.get("transaction_id")), "id": r.get("transaction_id"),
                    "emp": r.get("emp"),
                    "task": f"{r.get('task') or 'Bill'} (bill {r.get('bill_no') or '-'}, at "
                            f"{r.get('stage') or '-'}{', ' + r['project'] if r.get('project') else ''})",
                    "planned": planned, "actual": actual, "done": done,
                    "late": bool(done and planned and actual > planned)})
    return out


_DELEG_PLAN = ("CAST(GREATEST(COALESCE(d.first_complete_date,'1000-01-01 00:00:00'),"
               "COALESCE(d.second_complete_date,'1000-01-01 00:00:00'),"
               "COALESCE(d.third_complete_date,'1000-01-01 00:00:00')) AS DATETIME)")


def _delegation(codes, a, b, open_carry):
    # open_carry: also include tasks still open whose deadline passed before
    # the period, so "what is pending" shows carried-over work.
    window = f"{_DELEG_PLAN} BETWEEN '{a:%Y-%m-%d} 00:00:00' AND '{b:%Y-%m-%d} 23:59:59'"
    if open_carry:
        # Carried over: only rows still open on the portal (Pending / Revision,
        # APP.py:15984). A 'Shifted' row is retired: its work moved to a new row.
        window = (f"({window} OR (d.status IN ('Pending','Revision') AND {_DELEG_PLAN} < '{a:%Y-%m-%d} 00:00:00' "
                  f"AND {_DELEG_PLAN} >= '{EM_START:%Y-%m-%d} 00:00:00'))")
    rows = _q(f"""
        SELECT d.task_id, UPPER(TRIM(d.emp_code)) AS emp, d.task_name, d.status,
               d.first_complete_date AS first_date, d.second_complete_date AS second_date,
               d.final_complete_date AS actual, {_DELEG_PLAN} AS planned
          FROM alcovedb_2024.delegation_tasks d
          JOIN (SELECT MAX(id) AS mid FROM alcovedb_2024.delegation_tasks
                 WHERE emp_code IN ({_in_list(codes)}) GROUP BY task_id) L ON L.mid = d.id
         WHERE d.status <> 'Cancel' AND {window}
         ORDER BY planned
    """)
    out = []
    for r in rows:
        st = (r.get("status") or "").strip()
        done = st == "Complete"
        first, actual = _d(r.get("first_date")), _d(r.get("actual"))
        revised = r.get("second_date") not in (None, "", "None")
        late = done and (revised or (actual and first and actual > first))
        out.append({"source": "Delegation", "id": r.get("task_id"), "emp": r.get("emp"),
                    "task": r.get("task_name"), "status": st, "planned": _d(r.get("planned")),
                    "actual": actual if done else None, "done": done, "late": bool(late),
                    "revised": revised,
                    # Retired by a cross-week shift (APP.py:4451): not done for its own
                    # week (EM), but no longer open work - its new row carries it.
                    "shifted": st.lower().startswith("shifted")})
    return out


_ST_PLAN = ("CAST(CASE WHEN s.extension_count > 0 AND s.new_complete_date IS NOT NULL "
            "THEN s.new_complete_date ELSE s.complete_date END AS DATETIME)")


def _tickets(codes, a, b, open_carry):
    window = f"{_ST_PLAN} BETWEEN '{a:%Y-%m-%d} 00:00:00' AND '{b:%Y-%m-%d} 23:59:59'"
    if open_carry:
        window = f"({window} OR (s.status <> 'Complete' AND {_ST_PLAN} < '{a:%Y-%m-%d} 00:00:00'))"
    rows = _q(f"""
        SELECT s.id, UPPER(TRIM(s.solver_emp_code)) AS emp, s.task_name, s.status,
               s.extension_count, COALESCE(s.actual_time, s.action_time) AS actual,
               {_ST_PLAN} AS planned
          FROM alcovedb_2024.support_tickets s
         WHERE s.solver_emp_code IN ({_in_list(codes)})
           AND s.status IS NOT NULL AND s.status <> 'Cancel' AND {window}
         ORDER BY planned
    """)
    out = []
    for r in rows:
        st = (r.get("status") or "").strip()
        done = st == "Complete"
        planned, actual = _d(r.get("planned")), _d(r.get("actual"))
        out.append({"source": "Ticket", "id": r.get("id"), "emp": r.get("emp"),
                    "task": r.get("task_name"), "status": st, "planned": planned,
                    "actual": actual if done else None, "done": done,
                    "late": bool(done and actual and planned and actual > planned),
                    "extensions": int(r.get("extension_count") or 0)})
    return out


def fetch_split(fn, codes):
    """fn(codes) -> rows, for many people at once (scheduled jobs). _q stops at
    MAX_TASK_ROWS rows, so a full answer means the list was cut: split the
    codes in half and ask again, down to one person."""
    codes = list(codes)
    if not codes:
        return []
    rows = fn(codes)
    if len(rows) < MAX_TASK_ROWS or len(codes) == 1:
        return rows
    mid = len(codes) // 2
    return fetch_split(fn, codes[:mid]) + fetch_split(fn, codes[mid:])


def get_tasks(scope, who="me", period="today", status="all", source="all",
              date_from=None, date_to=None):
    """The tool behind every task question. Returns a compact dict for the
    model: per-person counts and the matching task lines."""
    codes = resolve_people(scope, who)
    a, b, label = period_range(period, date_from, date_to)
    status = (status or "all").lower()
    srcs = SOURCES if (source or "all").lower() == "all" else ((source or "").lower(),)
    if any(s not in SOURCES for s in srcs):
        raise ScopeError(f"Unknown source '{source}'.")
    open_carry = status in ("pending", "overdue")

    tasks, errors = [], []
    for s, fn in (("checklist", lambda: _checklist(codes, a, b)),
                  ("delegation", lambda: _delegation(codes, a, b, open_carry)),
                  ("ticket", lambda: _tickets(codes, a, b, open_carry)),
                  ("bill", lambda: _bills(codes, a, b, open_carry))):
        if s not in srcs:
            continue
        try:
            tasks += fn()
        except mcp_client.NotConnected:
            raise
        except Exception as exc:  # noqa: BLE001 - one source down must not hide the others
            errors.append(f"{s}: {str(exc)[:160]}")

    t_now = now()
    for t in tasks:
        if t["done"]:
            t["state"] = "delayed" if t["late"] else "on_time"
        elif t.get("shifted"):
            t["state"] = "shifted"            # moved to a new row: not pending work
        elif t["planned"] and t["planned"] < t_now:
            t["state"] = "overdue"
        else:
            t["state"] = "upcoming"

    def keep(t):
        return {"all": True, "pending": not t["done"] and t["state"] != "shifted",
                "overdue": t["state"] == "overdue",
                "upcoming": t["state"] == "upcoming", "done": t["done"],
                "delayed": t["state"] == "delayed", "on_time": t["state"] == "on_time"}.get(status, True)

    names = names_for(sorted({t["emp"] for t in tasks} | set(codes)))
    summary = {}
    for t in tasks:
        s = summary.setdefault(t["emp"], {"name": names.get(t["emp"], t["emp"]), "total": 0, "done": 0,
                                          "on_time": 0, "delayed": 0, "overdue": 0, "upcoming": 0,
                                          "shifted": 0})
        s["total"] += 1
        s["done"] += t["done"]
        s[t["state"]] += 1

    shown = [t for t in tasks if keep(t)]
    shown.sort(key=lambda t: (names.get(t["emp"], ""), t["planned"] or datetime.max))
    lines = [{"person": names.get(t["emp"], t["emp"]), "source": t["source"], "id": t["id"],
              "task": t["task"], "due": _fmt(t["planned"]), "done_at": _fmt(t["actual"]),
              "state": t["state"],
              **({"delay": t["delay"]} if t.get("delay") else {}),
              **({"extensions": t["extensions"]} if t.get("extensions") else {}),
              **({"revised": True} if t.get("revised") else {})}
             for t in shown[:80]]
    return {
        "period": label, "as_of": t_now.strftime("%d %b %Y %H:%M"),
        "people": [names.get(c, c) for c in codes],
        "filter": {"status": status, "source": source or "all"},
        "summary_by_person": list(summary.values()),
        "tasks": lines,
        "tasks_not_listed": max(0, len(shown) - len(lines)),
        "notes": [
            "Checklist counts as the EM Report does (Action On Time/Delayed = done, empty = not done).",
            "Delegation: latest row per task, Cancel dropped; a revised task counts as delayed.",
            "Tickets are on the solver; late is measured against the current agreed date.",
            "Bills (ERP Bill / Billing Data) are on the person the token is with; pending only "
            "while the ERP still shows it pending, Godown excluded, as on the Master Pending & "
            "Complete dashboard.",
            "This is a quick view of three sources. The official EM score is on the EM Report page.",
        ] + (["Pending also lists open delegations/tickets whose due date passed earlier."] if open_carry else []),
        **({"sources_failed": errors} if errors else {}),
    }


# ── FMS pending (Master Pending & Complete dashboard, APP.py _pc_fetch_pending_db) ──
# Every schema holding a `tasks` table is an FMS, except these (APP.py EXCLUDED_DBS).
_FMS_EXCLUDED = {
    "information_schema", "mysql", "performance_schema", "sys", "phpmyadmin", "bill_erp_data",
    "alcove_checklist", "checklist_data", "alcove_milap_db", "alcovedb_2024", "curing",
    "customer_handover_process", "customer_handover_process_triveni", "crm_2025", "fms_test",
    "fmsgui_test", "fms_triveni_task", "fms_triveni_main", "fms_curve_task", "fms_curve_main",
    "fms_curve_parallel",
}
# new_labour/material_creation_fms and labour_material_modification_merge_db1/2
# were listed here but are live FMS Engine schemas the portal includes
# (APP.py:29638 does not exclude them); dropping them hid e.g. Labour Creation
# #190 from every lookup (11-Dec-2026).
_FMS_DOER_COLS = ("actual_emp_code", "actual_emp_id", "emp_code", "employee_code",
                  "allocate_emp_code", "allocate_emp_id", "created_emp_id", "submit_emp_id")
_FMS_POOL = {"fms_budget_new": "emp_code"}
_FMS_NOT_TERMINAL = ("LOWER(`status`) NOT IN ('completed','done','cancelled','canceled','cancel',"
                     "'rejected')")
_FMS_WHERE = {"requisition_issue": _FMS_NOT_TERMINAL, "help_slip": _FMS_NOT_TERMINAL}
_SAFE_IDENT = re.compile(r"^[A-Za-z0-9_]+$")
_fms_cols_cache = {"at": 0.0, "cols": {}}


def _fms_schema_ok(s):
    s2 = (s or "").lower()
    return bool(_SAFE_IDENT.match(s or "")) and not (
        s2 in _FMS_EXCLUDED or "checklist" in s2 or "delegation" in s2 or s2.startswith("fms_con_"))


def _fms_columns():
    """{schema: {columns of its tasks table}}, cached for an hour. Direct
    MySQL reads INFORMATION_SCHEMA in one query; the MCP server denies that
    schema, so there it is search_objects('tasks') + describe_table each."""
    if time.time() - _fms_cols_cache["at"] < 3600 and _fms_cols_cache["cols"]:
        return _fms_cols_cache["cols"]
    out = {}
    if config.DATA_SOURCE != "mcp" and db_direct.configured() and time.time() >= _direct_down_until[0]:
        try:
            for r in db_direct.query("SELECT TABLE_SCHEMA AS s, COLUMN_NAME AS c FROM "
                                     "INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = 'tasks'", limit=20000):
                if _fms_schema_ok(r.get("s")):
                    out.setdefault(r["s"], set()).add(r.get("c"))
        except db_direct.DirectDBError:
            out = {}
    if not out:
        hits = mcp_client.call_tool("search_objects", {"pattern": "tasks"}) or {}
        dbs = sorted({h["database"] for h in hits.get("matches", [])
                      if h.get("table", "").lower() == "tasks" and _fms_schema_ok(h.get("database"))})

        def cols_of(db):
            try:
                d = mcp_client.call_tool("describe_table", {"database": db, "table": "tasks"}) or {}
                return db, {c.get("name") for c in d.get("columns", [])}
            except mcp_client.NotConnected:
                raise
            except Exception:  # noqa: BLE001 - one schema failing must not hide the rest
                return db, set()
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(6) as ex:
            out = {db: cols for db, cols in ex.map(cols_of, dbs) if cols}
    _fms_cols_cache.update(at=time.time(), cols=out)
    return out


def _txt(expr):
    """Text in one charset and collation, whatever the column is: a bare NULL
    (missing column) or a binary / latin1 column can't take COLLATE directly
    ("COLLATION 'utf8mb4_general_ci' is not valid for CHARACTER SET 'binary'"),
    and one such schema failed its whole UNION group."""
    return f"CONVERT({expr} USING utf8mb4) {_COLL}"


def _fms_branch(db, cols, codes):
    if "task_id" not in cols or "status" not in cols:
        return None
    doer = next((c for c in _FMS_DOER_COLS if c in cols), None)
    if not doer:
        return None
    pool = _FMS_POOL.get(db.lower())
    lst = _in_list(codes)
    match = f"UPPER(TRIM({_txt(f'`{doer}`')})) IN ({lst})"
    if pool and pool in cols and pool != doer:
        match = "(" + match + " OR " + " OR ".join(
            f"LOCATE('{c}', UPPER(COALESCE({_txt(f'`{pool}`')},''))) > 0" for c in codes) + ")"
    where = [_FMS_WHERE.get(db.lower(), "LOWER(`status`) = 'pending'"), match]
    if "current_stage" in cols and db.lower() not in _FMS_WHERE:
        where += ["COALESCE(`current_stage`,'') NOT IN ('Completed','Estimation')",
                  "UPPER(TRIM(COALESCE(`current_stage`,''))) <> 'STOP'"]
    if "is_view" in cols:
        where.append("`is_view` = 1")
    planned = "`planned_end_time`" if "planned_end_time" in cols else "NULL"
    if planned != "NULL":
        where.append(f"({planned} IS NULL OR {planned} >= '{EM_START:%Y-%m-%d}')")
    name = next((f"`{c}`" for c in ("task_name", "task_details", "task") if c in cols), "NULL")
    stage = "`current_stage`" if "current_stage" in cols else "NULL"
    proj = "`project`" if "project" in cols else "NULL"
    fms = "`fms_name`" if "fms_name" in cols else "NULL"
    return (f"SELECT {_txt(repr(db))} AS db, {_txt(fms)} AS fms, {_txt('`task_id`')} AS task_id, "
            f"{_txt(name)} AS task, {_txt(stage)} AS stage, "
            f"{_txt(proj)} AS project, {planned} AS planned, "
            f"UPPER(TRIM({_txt(f'`{doer}`')})) AS emp FROM `{db}`.`tasks` WHERE {' AND '.join(where)}")


def get_fms_pending(scope, who="me"):
    """Open FMS workflow steps (Master Pending dashboard) for people in scope."""
    codes = resolve_people(scope, who)
    if len(codes) > 60:
        raise ScopeError("Too many people for one FMS lookup: name a person or a smaller group.")
    branches = [b for db, cols in sorted(_fms_columns().items()) if (b := _fms_branch(db, cols, codes))]
    # The MCP server refuses statements over 8000 characters: pack the
    # per-schema SELECTs into UNIONs that stay under that.
    groups, cur = [], []
    for br in branches:
        if cur and len(" UNION ALL ".join(cur + [br])) > 7500:
            groups.append(cur)
            cur = []
        cur.append(br)
    if cur:
        groups.append(cur)
    rows, errors = [], []
    for g in groups:
        try:
            rows += _q(" UNION ALL ".join(g), limit=2000)
        except mcp_client.NotConnected:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc)[:160])
    names = names_for(sorted(set(codes) | {r.get("emp") for r in rows if _CODE_RE.match(r.get("emp") or "")}))
    t_now = now()
    items = []
    for r in rows:
        p = _d(r.get("planned"))
        items.append({"person": names.get(r.get("emp"), r.get("emp")),
                      "fms": r.get("fms") or r.get("db"), "db": r.get("db"), "task_id": r.get("task_id"),
                      "task": (r.get("task") or "")[:120], "stage": r.get("stage"),
                      "project": r.get("project"), "due": _fmt(p),
                      "state": "overdue" if p and p < t_now else "upcoming", "_p": p})
    items.sort(key=lambda x: (x["person"] or "", x["_p"] or datetime.max))
    by = {}
    for x in items:
        s = by.setdefault(x["person"], {"name": x["person"], "pending": 0, "overdue": 0})
        s["pending"] += 1
        s["overdue"] += x["state"] == "overdue"
    for x in items:
        x.pop("_p")
    return {"as_of": t_now.strftime("%d %b %Y %H:%M"), "people": [names.get(c, c) for c in codes],
            "summary_by_person": list(by.values()), "steps": items[:80],
            "steps_not_listed": max(0, len(items) - 80),
            "notes": ["Open FMS steps as on the Master Pending dashboard (status Pending, not "
                      "stopped or cancelled, due on or after 1 Apr 2026)."],
            **({"sources_failed": errors} if errors else {})}


# ── EM score (APP.py _em_pct: WND % = -(pending/total), on-time % = -(delayed/done)) ──
def get_em_score(scope, who="me", weeks=1):
    """Weekly WND scores for finished weeks (Mon–Sun), from Checklist,
    Delegation and Support Tickets, plus any score the management entered
    (em_report_score) which replaces both values for that week."""
    codes = resolve_people(scope, who)
    weeks = max(1, min(int(weeks or 1), 8))
    today = now().date()
    this_mon = today - timedelta(days=today.weekday())
    names = names_for(codes)
    out = []
    for k in range(weeks, 0, -1):
        a = this_mon - timedelta(days=7 * k)
        b = a + timedelta(days=6)
        rows, errors = [], []
        for s, fn in (("checklist", lambda: _checklist(codes, a, b)),
                      ("delegation", lambda: _delegation(codes, a, b, False)),
                      ("ticket", lambda: _tickets(codes, a, b, False))):
            try:
                rows += fn()
            except mcp_client.NotConnected:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{s}: {str(exc)[:120]}")
        per = {}
        for t in rows:
            p = per.setdefault(t["emp"], {"total": 0, "done": 0, "delayed": 0})
            p["total"] += 1
            p["done"] += t["done"]
            p["delayed"] += bool(t["done"] and t["late"])
        week = {"week": f"{a:%d %b} – {b:%d %b %Y}", "people": []}
        for c in codes:
            p = per.get(c, {"total": 0, "done": 0, "delayed": 0})
            pending = p["total"] - p["done"]
            week["people"].append({
                "name": names.get(c, c), "emp_code": c, **p, "pending": pending,
                "wnd_pct": round(-100 * pending / p["total"], 1) if p["total"] else None,
                "wnd_on_time_pct": round(-100 * p["delayed"] / p["done"], 1) if p["done"] else None})
        if errors:
            week["sources_failed"] = errors
        out.append(week)
    try:
        fy_start = date(today.year if today.month >= 4 else today.year - 1, 4, 1)
        manual = _q(f"SELECT emp_code, week_num, score, remarks FROM alcovedb_2024.em_report_score "
                    f"WHERE emp_code IN ({_in_list(codes)}) AND fy_year = {fy_start.year} "
                    f"ORDER BY week_num DESC", limit=50)
    except mcp_client.NotConnected:
        raise
    except Exception:  # noqa: BLE001 - optional
        manual = []
    return {"weeks": out, **({"scores_entered_by_management": manual} if manual else {}),
            "notes": ["WND % = -(pending ÷ total); WND on-time % = -(delayed ÷ done); 0 is best.",
                      "Counted from Checklist, Delegation and Support Tickets only. The official EM "
                      "Report also adds FMS steps, MOM, PMS and Group D, so its figure can differ."]}


# ── employee record (full access and HR only) ─────────────────────────────
_REC_SAFE = re.compile(r"[^A-Za-z .]")


def employee_record(who):
    """Every Employee_Master field of one or more employees (personal ones
    included); login secrets are blanked by the caller. Up to 5 matches."""
    q = (who or "").strip()
    up = q.upper()
    if _CODE_RE.match(up):
        where = f"Emp_Code = '{_code(up)}'"
    else:
        words = [w for w in _REC_SAFE.sub(" ", q).split() if w]
        if not words or sum(len(w) for w in words) < 3:
            raise ScopeError("Give an employee code or at least three letters of a name.")
        like = "%" + "%".join(words) + "%"
        where = f"(Person_Accountable LIKE '{like}' OR Employee_Name LIKE '{like}')"
    rows = _q(f"SELECT * FROM alcovedb_2024.Employee_Master WHERE {where} ORDER BY Person_Accountable", limit=5)
    if not rows:
        raise ScopeError(f"No employee matches '{who}'.")
    return [{k: v for k, v in r.items() if v not in (None, "")} for r in rows]
