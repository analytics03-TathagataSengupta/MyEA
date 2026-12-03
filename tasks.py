"""
Task data for the bot, read either directly from MySQL (db_direct, read-only
session) or through alcove_mcp_server (mcp_client.run_query): see _q().

ACCESS MODEL: who is asking comes only from the WhatsApp sender's number,
never from the model or the message text.

  * The sender's number is matched to ONE active employee in
    Employee_Master (Whatsapp, else Contact_number), or to an admin-set
    override (store.phone_overrides).
  * They may see themselves plus everyone beneath them by HOD_ID or
    Reporting_DOER_id, walked like alcove_mcp_server/db.visible_emp_codes:
    the same collation fix, self-reference guard, junk-parent guard and
    depth cap.
  * Phones in ADMIN_PHONES may see anyone.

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
"""

import re
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import config
import db_direct
import mcp_client
import store

TZ = ZoneInfo(config.TIMEZONE)
EM_START = date(2026, 4, 1)           # the EM Report never scans earlier
_CODE_RE = re.compile(r"^[A-Z]{2}[0-9]{6}$")
_COLL = "COLLATE utf8mb4_general_ci"
MAX_TASK_ROWS = 400
SOURCES = ("checklist", "delegation", "ticket")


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


_EMP_COLS = ("Emp_Code, Person_Accountable AS name, Designation, Department, "
             "HOD_ID, Reporting_DOER_id, STATUS")


def identify(phone):
    """The employee behind a WhatsApp number, or None. Returns a dict with
    emp_code, name, designation, department; plus 'ambiguous' when the
    number is on several active rows (we then refuse to guess)."""
    override = store.override_for(phone)
    if override:
        rows = _q(f"SELECT {_EMP_COLS} FROM alcovedb_2024.Employee_Master "
                  f"WHERE Emp_Code = '{_code(override)}' AND STATUS <> 'INACTIVE'", limit=1)
        return _person(rows[0]) if rows else None

    ten = _phone_digits(phone)
    if not ten:
        return None
    rows = _q(f"SELECT {_EMP_COLS} FROM alcovedb_2024.Employee_Master "
              f"WHERE STATUS <> 'INACTIVE' "
              f"AND (Whatsapp LIKE '%{ten}%' OR Contact_number LIKE '%{ten}%')", limit=10)
    people = {}
    for r in rows:
        try:
            people[_code(r.get("Emp_Code"))] = r
        except ValueError:
            continue
    if not people:
        return None
    if len(people) > 1:
        return {"ambiguous": True, "candidates": sorted(people)}
    return _person(next(iter(people.values())))


def _person(r):
    return {"emp_code": _code(r.get("Emp_Code")), "name": (r.get("name") or "").strip(),
            "designation": (r.get("Designation") or "").strip(),
            "department": (r.get("Department") or "").strip()}


def visible_codes(emp_code, max_depth=5):
    """emp_code plus everyone beneath them by HOD_ID or Reporting_DOER_id."""
    me = _code(emp_code)
    seen, frontier = {me}, [me]
    for _ in range(max_depth):
        if not frontier:
            break
        lst = _in_list(frontier)
        rows = _q(f"SELECT DISTINCT Emp_Code FROM alcovedb_2024.Employee_Master "
                  f"WHERE STATUS <> 'INACTIVE' "
                  f"AND (HOD_ID {_COLL} IN ({lst}) OR Reporting_DOER_id {_COLL} IN ({lst})) "
                  f"AND Emp_Code {_COLL} NOT IN ({lst}) "
                  f"AND TRIM(COALESCE(Emp_Code,'')) <> ''", limit=2000)
        found = set()
        for r in rows:
            try:
                found.add(_code(r.get("Emp_Code")))
            except ValueError:
                pass
        frontier = sorted(found - seen)
        seen |= found
    return sorted(seen)


class Scope:
    """What one asker may see. all_access=True only for ADMIN_PHONES."""

    def __init__(self, me, codes, all_access=False):
        self.me = me                    # person dict
        self.codes = set(codes)
        self.all_access = all_access

    def allows(self, code):
        return self.all_access or code in self.codes


def scope_for(person, phone):
    digits = re.sub(r"\D", "", phone or "")
    admin = digits in config.ADMIN_PHONES
    return Scope(person, visible_codes(person["emp_code"]), all_access=admin)


# ── people ──────────────────────────────────────────────────────────────────
def team(scope):
    if scope.all_access and len(scope.codes) <= 1:
        return [{"emp_code": scope.me["emp_code"], "name": scope.me["name"],
                 "note": "Admin number: ask about anyone by name or code."}]
    rows = _q(f"SELECT Emp_Code, Person_Accountable AS name, Designation, Department "
              f"FROM alcovedb_2024.Employee_Master WHERE Emp_Code IN ({_in_list(scope.codes)}) "
              f"ORDER BY Person_Accountable", limit=2000)
    return [{"emp_code": r["Emp_Code"].strip().upper(), "name": (r.get("name") or "").strip(),
             "designation": r.get("Designation"), "department": r.get("Department"),
             "is_you": r["Emp_Code"].strip().upper() == scope.me["emp_code"]} for r in rows]


def resolve_people(scope, who):
    """Turns the model's 'who' into employee codes inside the scope.
    who: 'me' | 'team' | an employee code | part of a name."""
    w = (who or "me").strip()
    if w.lower() in ("", "me", "self", "myself"):
        return [scope.me["emp_code"]]
    if w.lower() in ("team", "my team", "all", "everyone"):
        if scope.all_access and len(scope.codes) <= 1:
            raise ScopeError("Name the person: an admin number has no team of its own.")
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
              f"WHERE STATUS <> 'INACTIVE' AND Person_Accountable LIKE '{like}' {where}", limit=20)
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


_DELEG_PLAN = ("CAST(GREATEST(COALESCE(d.first_complete_date,'1000-01-01 00:00:00'),"
               "COALESCE(d.second_complete_date,'1000-01-01 00:00:00'),"
               "COALESCE(d.third_complete_date,'1000-01-01 00:00:00')) AS DATETIME)")


def _delegation(codes, a, b, open_carry):
    # open_carry: also include tasks still open whose deadline passed before
    # the period, so "what is pending" shows carried-over work.
    window = f"{_DELEG_PLAN} BETWEEN '{a:%Y-%m-%d} 00:00:00' AND '{b:%Y-%m-%d} 23:59:59'"
    if open_carry:
        window = (f"({window} OR (d.status <> 'Complete' AND {_DELEG_PLAN} < '{a:%Y-%m-%d} 00:00:00' "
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
                    "revised": revised})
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
                  ("ticket", lambda: _tickets(codes, a, b, open_carry))):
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
        elif t["planned"] and t["planned"] < t_now:
            t["state"] = "overdue"
        else:
            t["state"] = "upcoming"

    def keep(t):
        return {"all": True, "pending": not t["done"], "overdue": t["state"] == "overdue",
                "upcoming": t["state"] == "upcoming", "done": t["done"],
                "delayed": t["state"] == "delayed", "on_time": t["state"] == "on_time"}.get(status, True)

    names = names_for(sorted({t["emp"] for t in tasks} | set(codes)))
    summary = {}
    for t in tasks:
        s = summary.setdefault(t["emp"], {"name": names.get(t["emp"], t["emp"]), "total": 0, "done": 0,
                                          "on_time": 0, "delayed": 0, "overdue": 0, "upcoming": 0})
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
            "This is a quick view of three sources. The official EM score is on the EM Report page.",
        ] + (["Pending also lists open delegations/tickets whose due date passed earlier."] if open_carry else []),
        **({"sources_failed": errors} if errors else {}),
    }
