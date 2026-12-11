"""
"Who changed this?" (owner, 11-Dec-2026): the change history of one task -
every change of date / deadline, doer, step, status and cancel: who, when,
old -> new where the portal recorded it, and the remark. Read-only.

FINDING THE TASK
  features.work_finder._find / _one (every FMS schema, engine and legacy, by
  task_id or 'XXX-<n>' label; ST-n tickets; MOM; DEL- delegations), plus
  checklist items by id ('CL-123' or kind='checklist').

HISTORY SOURCES (New Intrasite V2)
  FMS task
    <db>.task_updates   one row per hand-off (from_stage -> to_stage, decision,
                        remark, actual_time, submitter submit_emp_id /
                        submit_id / actual_emp_*), fms_engine.py submit path;
                        PC revisions also land here (update_type 'R<n>',
                        next_planned_end_time, updated_by: APP.py:35580
                        _pc_log_revision, the bot's pc_desk.log_revision)
    <db>.pc_updates     legacy FMS revision log (same _pc_log_revision row;
                        HOD_LIVE_COLUMNS APP.py:912 lists the pc_updates tables)
    pc_followup.followups  every PC follow-up revision (followup_no,
                        followup_date = the new date, remark, pc_emp_code,
                        created_at; withdrawn = is_view 0, APP.py:30798/30825)
    alcovedb_2024.fms_task_cancellations  who cancelled, when, remark,
                        prev_stage (APP.py:33480 legacy, fms_engine.py:3647)
    alcovedb_2024.fms_engine_audit  raise / submit / cancel by whom
                        (fms_engine.py:5442 _audit; detail JSON with task_id)
    NOT RECORDED: a change of an FMS doer. transfer_employee_tasks.py rewrites
    the code columns in place and skips log tables; the engine has no
    reassign route. A planned_end_time edited directly is not logged either.
  Support ticket
    support_tickets      raised (submitted_date, raiser), first due complete_date
    alcovedb_2024.ticket_extension_history  every extension / status action
                        (extension_number, new_complete_date, remarks, status,
                        timestamp; APP.py:13482-13520; the actor is not stored)
    alcovedb_2024.ticket_solver_log  solver changes old -> new,
                        changed_by_emp_code (APP.py:13967)
    pc_followup.followups source_db 'support_ticket'
  Delegation
    alcovedb_2024.delegation_tasks  every row of the task_id is one version
                        (doer emp_code, first/second/third/final dates, status,
                        created_by - on a cancel the canceller, APP.py:17052)
    alcovedb_2024.delegation_task_history  action, old/new first..final dates,
                        changed_by, remarks, created_at (APP.py:14838
                        insert_history, :15433), keyed by delegation_tasks.id
  Checklist
    alcove_checklist.checklist_edit_log  EDIT / REOPEN / REASSIGN / DELETE with
                        before_row / after_row JSON, by_emp, at
                        (checklist_hub.py:109-137)
    pc_followup.followups source_db 'checklist'
  MOM
    mom.tasks           task_date, revision_date (effective due), doer
    mom.pc_revision_history  task_date (before) -> revision_date, submitted_by,
                        revision_submit_time (APP.py:41253; read at :34817)
    pc_followup.followups source_db 'mom'

VISIBILITY (work_finder / tracker details): the task's doer, pool, raiser, the
HOD of the doer (fms_engine.py:5989-6004 'involved'), the view-all lists
(work_finder._view_all: fms_engine.py:2974 fms_can_view_all, APP.py:33201
FMS_VIEW_CANCEL_ONLY) and the full-access list. For tickets the doer is the
solver (and any earlier solver), for delegations the doer and the giver,
for checklist / MOM the doer.
"""

import json
import re
from datetime import date, datetime

import tasks

NAME = "audit_trail"
PROMPT = ("- Audit trail: 'who changed the date / doer / step of task N', 'who cancelled / reassigned it', 'history "
          "of ST-123 / DEL-... / checklist 456 / MOM 52' -> audit_task_changes (ref + the asker's words as hint; "
          "kind for checklist). Shows every recorded change with who, when, old -> new and remark; says plainly "
          "what the portal does not record.")

FOLLOWUP = "pc_followup.followups"
# checklist_edit_log row fields worth showing (no personal data there, but keep it to work fields)
CHECKLIST_FIELDS = ("EMP_ID", "task_name", "frequency", "dates", "actual_date", "Action", "Delay", "status")


def _wf():
    from features import work_finder
    return work_finder


def _codes(v):
    return [c for c in (x.strip().upper() for x in re.split(r"[,;\s]+", str(v or ""))) if tasks._CODE_RE.match(c)]


def _lit(s):
    return "'" + re.sub(r"[^A-Za-z0-9 _\-/#.]", "", str(s)) + "'"


def _dt(v):
    if v in (None, "", "None"):
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    return tasks._d(v)


def _fmt(v):
    d = _dt(v)
    if not d:
        return None
    return d.strftime("%d %b %Y") if (d.hour, d.minute, d.second) == (0, 0, 0) else d.strftime("%d %b %Y %H:%M")


def _try(label, fn, missing):
    try:
        return fn()
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001 - a source that does not exist here is reported, not fatal
        missing.append(f"{label}: {str(exc)[:120]}")
        return None


def _ev(at, what, by="", old=None, new=None, remark=None, source=""):
    return {"_at": _dt(at), "what": what, "by": by or None, "old": old, "new": new,
            "remark": (str(remark).strip()[:200] or None) if remark else None, "source": source}


# ── access ─────────────────────────────────────────────────────────────────
def _mine(scope):
    return {str(c).strip().upper() for c in [scope.me.get("emp_code"), *scope.me.get("aliases", [])] if c}


def _hod(code):
    return _wf()._hod_of(code) if code else ""


def _check(scope, doers=(), raisers=(), others=(), defn=None, db=""):
    """work_finder's rule: involved (doer / pool / raiser / HOD of the doer) or view-all or full access."""
    mine = _mine(scope)
    people = {c for c in [*doers, *raisers, *others] if c}
    if scope.all_access or mine & people:
        return
    for d in doers:
        if d and _hod(d) in mine:
            return
    if _wf()._view_all(scope, defn, db):
        return
    raise tasks.ScopeError("Only the task's doer, raiser, pool, the doer's HOD, the FMS's viewers and the "
                           "full-access team can see its change history. Its status: ask 'status of <id>'.")


# ── shared: PC follow-ups ───────────────────────────────────────────────────
def _followups(source_db, task_id, first_due, missing):
    rows = _try("PC follow-ups", lambda: tasks._q(
        f"SELECT id, followup_no, followup_date, current_stage, remark, pc_emp_code, created_at, is_view "
        f"FROM {FOLLOWUP} WHERE source_db = {_lit(source_db)} AND task_id = {_lit(str(task_id))} ORDER BY id",
        database="pc_followup", limit=60), missing) or []
    out, prev = [], first_due
    for r in rows:
        live = str(r.get("is_view")) not in ("0", "False")
        out.append(_ev(r.get("created_at"), f"Deadline revised by PC follow-up R{r.get('followup_no')}"
                       + ("" if live else " (later withdrawn)"), r.get("pc_emp_code"), _fmt(prev),
                       _fmt(r.get("followup_date")), r.get("remark"), "pc_followup.followups"))
        if live:
            prev = r.get("followup_date")
    return out


# ── FMS ────────────────────────────────────────────────────────────────────
def _fms(scope, db, task_id):
    wf = _wf()
    row = wf._full_row(db, task_id)
    if not row:
        raise tasks.ScopeError(f"Task #{task_id} is gone from {db}.")
    defn = wf._defn_for(db, row.get("fms"))
    doer = (_codes(row.get("doer")) or [""])[0]
    _check(scope, [doer], _codes(row.get("raiser")), _codes(row.get("pool")), defn, db)
    missing, ev = [], []
    if row.get("created"):
        ev.append(_ev(row["created"], "Task raised", ",".join(_codes(row.get("raiser"))), source=f"{db}.tasks"))

    tu = _try(f"{db}.task_updates", lambda: tasks._q(
        f"SELECT * FROM `{db}`.`task_updates` WHERE task_id = {int(task_id)} ORDER BY 1", database=db, limit=200),
        missing)
    first_due = None
    for h in tu or []:
        rev = str(h.get("update_type") or h.get("pc_update_stage") or "")
        nxt = h.get("next_planned_end_time")
        by = next((h.get(c) for c in ("updated_by", "submit_emp_id", "submit_id", "actual_emp_id", "actual_emp_code",
                                      "emp_id") if h.get(c)), "")
        at = h.get("updated_at") or h.get("actual_time") or h.get("created_at")
        if re.fullmatch(r"R\d+", rev.strip()) and nxt:
            ev.append(_ev(at, f"Deadline revised ({rev.strip()})", by, None, _fmt(nxt), h.get("remark"),
                          f"{db}.task_updates"))
            continue
        frm, to = h.get("from_stage"), h.get("to_stage")
        if frm or to or h.get("decision"):
            dec = str(h.get("decision") or "").strip()
            what = "Cancelled" if "cancel" in f"{to} {dec}".lower() else "Step moved"
            ev.append(_ev(h.get("actual_time") or at, what + (f" ({dec})" if dec else ""), by, frm, to,
                          h.get("remark"), f"{db}.task_updates"))
        if first_due is None and h.get("planned_end_time"):
            first_due = h.get("planned_end_time")

    # engine FMS have no pc_updates table: its absence is normal, not a missing source
    pcu = _try(f"{db}.pc_updates", lambda: tasks._q(
        f"SELECT * FROM `{db}`.`pc_updates` WHERE task_id = {int(task_id)} ORDER BY 1", database=db, limit=60), [])
    for h in pcu or []:
        nxt = h.get("next_planned_end_time") or h.get("followup_date")
        if not nxt:
            continue
        ev.append(_ev(h.get("updated_at") or h.get("created_at"),
                      f"Deadline revised ({h.get('update_type') or h.get('pc_update_stage') or 'PC update'})",
                      h.get("updated_by") or h.get("pc_emp_code"),
                      _fmt(h.get("planned_end_time") or h.get("1st_planned_end_time")), _fmt(nxt), h.get("remark"),
                      f"{db}.pc_updates"))
    ev += _followups(db, task_id, first_due or row.get("planned"), missing)

    canc = _try("fms_task_cancellations", lambda: tasks._q(
        "SELECT cancelled_by, cancelled_by_emp_code, cancelled_at, remark, prev_stage, prev_status "
        "FROM alcovedb_2024.fms_task_cancellations WHERE is_view = 1 "
        f"AND source_db = {_lit(db)} AND task_id = {_lit(str(task_id))} ORDER BY id", limit=10), missing)
    for c in canc or []:
        ev.append(_ev(c.get("cancelled_at"), "Cancelled", c.get("cancelled_by_emp_code") or c.get("cancelled_by"),
                      " / ".join(str(x) for x in (c.get("prev_stage"), c.get("prev_status")) if x) or None,
                      "Cancelled", c.get("remark"), "fms_task_cancellations"))

    if defn:
        n = int(task_id)
        aud = _try("fms_engine_audit", lambda: tasks._q(
            "SELECT * FROM alcovedb_2024.fms_engine_audit "
            f"WHERE fms_id = {int(defn['fms_id'])} AND action IN ('raise','cancel') "
            f"AND (detail LIKE '%\"task_id\": {n},%' OR detail LIKE '%\"task_id\": {n}}}%') ORDER BY 1",
            limit=60), missing)
        for a in aud or []:
            try:
                d = json.loads(a.get("detail") or "{}")
            except (TypeError, ValueError):
                d = {}
            act = str(a.get("action") or "")
            at = a.get("created_at") or a.get("at") or a.get("ts")
            if act == "raise" and not _codes(row.get("raiser")):
                ev.append(_ev(at, "Task raised", a.get("emp_code"), remark=d.get("source"), source="fms_engine_audit"))
            elif act == "cancel" and not canc:
                ev.append(_ev(at, "Cancelled", a.get("emp_code"), source="fms_engine_audit"))

    title = (defn or {}).get("title") or row.get("fms") or db
    head = {"kind": "FMS", "fms": title, "db": db, "task_id": row.get("task_id"), "task": row.get("task"),
            "project": row.get("project"), "now": {"step": row.get("stage"), "status": "Cancelled" if str(
                row.get("live")) in ("0", "False") else row.get("status"), "doer": doer or None,
                "deadline": _fmt(row.get("planned"))}}
    not_rec = ["A change of doer on an FMS task is not logged by the portal (tasks moved with "
               "transfer_employee_tasks.py are rewritten in place); a deadline edited directly in the table is "
               "not logged either."]
    return head, ev, missing, not_rec


# ── support ticket ─────────────────────────────────────────────────────────
def _ticket(scope, num):
    rows = tasks._q("SELECT id, raiser_emp_code, solver_emp_code, task_name, status, complete_date, new_complete_date, "
                    "extension_count, submitted_date, action_time, actual_time, remarks "
                    f"FROM alcovedb_2024.support_tickets WHERE id = {int(num)}", limit=1)
    if not rows:
        raise tasks.ScopeError(f"No support ticket ST-{int(num)}.")
    t = rows[0]
    missing, ev = [], []
    sol = _try("ticket_solver_log", lambda: tasks._q(
        "SELECT * FROM alcovedb_2024.ticket_solver_log "
        f"WHERE ticket_id = {int(num)} ORDER BY 1", limit=40), missing) or []
    past = {c for s in sol for c in _codes(f"{s.get('old_solver_emp_code')} {s.get('new_solver_emp_code')}")}
    _check(scope, [str(t.get("solver_emp_code") or "").strip().upper()], [str(t.get("raiser_emp_code") or "").strip().upper()],
           past)
    ev.append(_ev(t.get("submitted_date"), "Ticket raised", t.get("raiser_emp_code"), None,
                  f"to {t.get('solver_emp_code')}, due {_fmt(t.get('complete_date'))}", source="support_tickets"))
    for s in sol:
        ev.append(_ev(s.get("changed_at") or s.get("created_at"), "Solver changed", s.get("changed_by_emp_code"),
                      s.get("old_solver_emp_code"), s.get("new_solver_emp_code"), source="ticket_solver_log"))
    ext = _try("ticket_extension_history", lambda: tasks._q(
        "SELECT * FROM alcovedb_2024.ticket_extension_history "
        f"WHERE ticket_id = {int(num)} ORDER BY `timestamp`, id", limit=60), missing) or []
    prev = t.get("complete_date")
    for h in ext:
        st = str(h.get("status") or "")
        if st == "Revision":
            ev.append(_ev(h.get("timestamp"), f"Deadline extended (extension {h.get('extension_number')})",
                          "not recorded (the solver extends)", _fmt(prev), _fmt(h.get("new_complete_date")),
                          h.get("remarks"), "ticket_extension_history"))
            prev = h.get("new_complete_date")
        else:
            ev.append(_ev(h.get("timestamp"), f"Status set to {st or '?'}", "not recorded", None, st or None,
                          h.get("remarks"), "ticket_extension_history"))
    ev += _followups("support_ticket", num, t.get("new_complete_date") or t.get("complete_date"), missing)
    head = {"kind": "Support ticket", "task_id": f"ST-{t['id']}", "task": t.get("task_name"),
            "now": {"status": t.get("status"), "solver": t.get("solver_emp_code"), "raiser": t.get("raiser_emp_code"),
                    "deadline": _fmt(t.get("new_complete_date") or t.get("complete_date")),
                    "extensions": t.get("extension_count")}}
    return head, ev, missing, ["Who pressed Extend / Complete on a ticket is not stored (ticket_extension_history "
                               "has no actor column); it is the solver's screen."]


# ── delegation ─────────────────────────────────────────────────────────────
_DATES = ("first_complete_date", "second_complete_date", "third_complete_date", "final_complete_date")


def _delegation(scope, ref):
    rows = tasks._q("SELECT id, task_id, emp_code, task_name, status, first_complete_date, second_complete_date, "
                    "third_complete_date, final_complete_date, created_by, created_at, updated_at, "
                    "reporting_doer_emp_code, submit_count, remarks FROM alcovedb_2024.delegation_tasks "
                    f"WHERE task_id = {_lit(ref.upper())} ORDER BY id", limit=40)
    if not rows:
        raise tasks.ScopeError(f"No delegation {ref}.")
    doers = sorted({str(r.get("emp_code") or "").strip().upper() for r in rows} - {""})
    givers = sorted({str(r.get("created_by") or "").strip().upper() for r in rows[:1]}
                    | {str(r.get("reporting_doer_emp_code") or "").strip().upper() for r in rows} - {""})
    _check(scope, doers, givers)
    missing, ev = [], []
    prev = None
    for r in rows:
        if prev is None:
            ev.append(_ev(r.get("created_at"), "Delegation given", r.get("created_by"), None,
                          f"to {r.get('emp_code')}, due {_fmt(r.get('first_complete_date'))}",
                          source="delegation_tasks"))
        else:
            if str(r.get("emp_code") or "").strip().upper() != str(prev.get("emp_code") or "").strip().upper():
                ev.append(_ev(r.get("created_at"), "Doer changed", r.get("created_by"), prev.get("emp_code"),
                              r.get("emp_code"), source="delegation_tasks (new row)"))
            for k in _DATES:
                if _fmt(r.get(k)) != _fmt(prev.get(k)) and r.get(k):
                    ev.append(_ev(r.get("created_at"), f"{k.split('_')[0].title()} date changed", r.get("created_by"),
                                  _fmt(prev.get(k)), _fmt(r.get(k)), source="delegation_tasks (new row)"))
        if str(r.get("status")) in ("Cancel", "C"):
            ev.append(_ev(r.get("updated_at"), "Cancelled", r.get("created_by"), None, "Cancel", r.get("remarks"),
                          "delegation_tasks (APP.py:17052: created_by = canceller)"))
        prev = r
    ids = ",".join(str(int(r["id"])) for r in rows if str(r.get("id")).isdigit())
    hist = _try("delegation_task_history", lambda: tasks._q(
        f"SELECT * FROM alcovedb_2024.delegation_task_history WHERE delegation_id IN ({ids}) ORDER BY 1",
        limit=80), missing) if ids else []
    for h in hist or []:
        changes = []
        for k in ("first", "second", "third", "final"):
            o, n = _fmt(h.get(f"old_{k}_date")), _fmt(h.get(f"new_{k}_date"))
            if o != n and (o or n):
                changes.append(f"{k}: {o or '-'} -> {n or '-'}")
        ev.append(_ev(h.get("created_at"), str(h.get("action") or "Changed"), h.get("changed_by"), None,
                      "; ".join(changes) or None, h.get("remarks"), "delegation_task_history"))
    last = rows[-1]
    head = {"kind": "Delegation", "task_id": last.get("task_id"), "task": last.get("task_name"),
            "now": {"status": last.get("status"), "doer": last.get("emp_code"),
                    "deadline": _fmt(last.get("final_complete_date")), "revisions": last.get("submit_count")}}
    return head, ev, missing, []


# ── checklist ──────────────────────────────────────────────────────────────
def _checklist(scope, num):
    rows = tasks._q("SELECT id, EMP_ID, task_name, frequency, dates, actual_date, Action FROM "
                    f"alcove_checklist.checklist_data WHERE id = {int(num)}", database="alcove_checklist", limit=1)
    missing, ev = [], []
    log = _try("checklist_edit_log", lambda: tasks._q(
        "SELECT id, action, task_id, before_row, after_row, by_emp, at FROM alcove_checklist.checklist_edit_log "
        f"WHERE task_id = {int(num)} ORDER BY id", database="alcove_checklist", limit=60), missing) or []
    if not rows and not log:
        raise tasks.ScopeError(f"No checklist item {int(num)}.")
    doers = set()
    if rows:
        doers.add(str(rows[0].get("EMP_ID") or "").strip().upper())
    for lg in log:
        for k in ("before_row", "after_row"):
            try:
                doers.add(str((json.loads(lg.get(k) or "{}") or {}).get("EMP_ID") or "").strip().upper())
            except (TypeError, ValueError, AttributeError):
                pass
    _check(scope, sorted(doers - {""}))
    for lg in log:
        try:
            b = json.loads(lg.get("before_row") or "{}") or {}
            a = json.loads(lg.get("after_row") or "{}") or {}
        except (TypeError, ValueError):
            b, a = {}, {}
        act = str(lg.get("action") or "")
        changes = [(k, b.get(k), a.get(k)) for k in CHECKLIST_FIELDS if str(b.get(k)) != str(a.get(k))]
        if act == "DELETE":
            ev.append(_ev(lg.get("at"), "Deleted", lg.get("by_emp"), b.get("task_name"), None,
                          source="checklist_edit_log"))
            continue
        what = {"REASSIGN": "Doer changed", "REOPEN": "Reopened", "EDIT": "Edited"}.get(act, act.title() or "Changed")
        if not changes:
            ev.append(_ev(lg.get("at"), what, lg.get("by_emp"), source="checklist_edit_log"))
        for k, o, n in changes:
            ev.append(_ev(lg.get("at"), f"{what}: {k}", lg.get("by_emp"), o, n, source="checklist_edit_log"))
    first = rows[0].get("dates") if rows else None
    ev += _followups("checklist", num, first, missing)
    r = rows[0] if rows else {}
    head = {"kind": "Checklist", "task_id": int(num), "task": r.get("task_name"),
            "now": {"doer": r.get("EMP_ID"), "due": _fmt(r.get("dates")), "done": _fmt(r.get("actual_date")),
                    "action": r.get("Action")} if rows else {"status": "deleted"}}
    return head, ev, missing, ["Checklist edits before the edit log existed (checklist_hub.py) are not recorded."]


# ── MOM ────────────────────────────────────────────────────────────────────
def _mom(scope, num):
    rows = tasks._q("SELECT task_id, task, task_doer, emp_code, task_date, revision_date, status, meeting_name, "
                    f"actual_done_time, is_view FROM mom.tasks WHERE task_id = {int(num)}", database="mom", limit=1)
    if not rows:
        raise tasks.ScopeError(f"No MOM item {int(num)}.")
    t = rows[0]
    doer = str(t.get("task_doer") or t.get("emp_code") or "").strip().upper()
    _check(scope, [doer])
    missing, ev = [], []
    hist = None
    for sch in ("mom", "alcovedb_2024"):          # APP.py:34817 reads mom.; sql/mom_schema.sql names alcovedb_2024.
        tmp = []
        hist = _try(f"{sch}.pc_revision_history", lambda s=sch: tasks._q(
            f"SELECT * FROM {s}.pc_revision_history WHERE task_id = {int(num)} ORDER BY 1",
            database=s, limit=60), tmp)
        if hist is not None:
            break
        missing += tmp
    for h in hist or []:
        ev.append(_ev(h.get("revision_submit_time"), "Due date revised", h.get("submitted_by"), _fmt(h.get("task_date")),
                      _fmt(h.get("revision_date")), source="pc_revision_history"))
    ev += _followups("mom", num, t.get("revision_date") or t.get("task_date"), missing)
    if t.get("actual_done_time"):
        ev.append(_ev(t["actual_done_time"], "Marked done", doer, source="mom.tasks"))
    head = {"kind": "MOM", "task_id": t.get("task_id"), "task": t.get("task"), "meeting": t.get("meeting_name"),
            "now": {"status": "Removed" if str(t.get("is_view")) == "0" else t.get("status"), "doer": doer,
                    "due": _fmt(t.get("revision_date") or t.get("task_date")),
                    **({"first_due": _fmt(t.get("task_date"))} if t.get("revision_date") else {})}}
    return head, ev, missing, ["The portal's MOM revision form stores 'Process Coordinator' as who revised, "
                               "not a person (APP.py:41241)."]


# ── entry ──────────────────────────────────────────────────────────────────
def changes(scope, ref, hint="", kind="", db=""):
    ref = (ref or "").strip()
    if not ref or len(ref) > 60:
        raise tasks.ScopeError("Give the task id, e.g. 190, ESTI-597, ST-1234, DEL-20261203-0001, checklist 456.")
    kind = (kind or "").strip().lower()
    up = ref.upper().replace(" ", "")
    num = re.sub(r"\D", "", up)
    if kind == "checklist" or re.fullmatch(r"(CL|CHECKLIST)-?\d+", up):
        head, ev, missing, notrec = _checklist(scope, int(num))
    elif kind == "delegation" or up.startswith("DEL-") or re.fullmatch(r"T\d{6}", up):
        head, ev, missing, notrec = _delegation(scope, up)
    elif kind in ("ticket", "support_ticket") or re.fullmatch(r"ST-?\d+", up):
        head, ev, missing, notrec = _ticket(scope, int(num))
    elif kind == "mom" or re.fullmatch(r"MOM-?\d+", up):
        head, ev, missing, notrec = _mom(scope, int(num))
    else:
        r = _wf()._one(ref, hint, db)
        k = r.get("kind")
        if k == "Ticket":
            head, ev, missing, notrec = _ticket(scope, int(r["task_id"]))
        elif k == "MOM":
            head, ev, missing, notrec = _mom(scope, int(r["task_id"]))
        elif k == "Delegation":
            head, ev, missing, notrec = _delegation(scope, str(r["task_id"]))
        else:
            head, ev, missing, notrec = _fms(scope, r["db"], r["task_id"])
    # the same PC revision is written to followups, pc_updates and task_updates: keep one
    seen, out = {}, []
    ev.sort(key=lambda e: e["_at"] or datetime.min)
    for e in ev:
        if e["what"].startswith("Deadline revised") and e.get("new"):
            key = e["new"]
            if key in seen and e["_at"] and seen[key]["_at"] and abs((e["_at"] - seen[key]["_at"]).total_seconds()) < 600:
                seen[key]["source"] += f" + {e['source']}"
                seen[key]["old"] = seen[key]["old"] or e["old"]
                continue
            seen[key] = e
        out.append(e)
    codes = {c for e in out for c in _codes(e.get("by"))}
    codes |= {c for e in out for c in _codes(f"{e.get('old')} {e.get('new')}") if e["what"] in ("Doer changed", "Solver changed")}
    for v in (head.get("now") or {}).values():
        codes |= set(_codes(v))
    names = tasks.names_for(sorted(codes)) if codes else {}

    def nm(v):
        if not v:
            return v
        c = str(v).strip().upper()
        if c == "ADMIN":
            return "the portal's 'admin' login (no person recorded)"
        return names.get(c, v) if tasks._CODE_RE.match(c) else v

    events = []
    for e in out:
        x = {"when": e["_at"].strftime("%d %b %Y %H:%M") if e["_at"] else None, "what": e["what"],
             "by": nm(e["by"])}
        if e["what"] in ("Doer changed", "Solver changed"):
            e["old"], e["new"] = nm(e["old"]), nm(e["new"])
        if e.get("old") is not None or e.get("new") is not None:
            x["change"] = f"{e.get('old') or '-'} -> {e.get('new') or '-'}"
        if e.get("remark"):
            x["remark"] = e["remark"]
        x["source"] = e["source"]
        events.append(x)
    now = head.get("now") or {}
    for k in ("doer", "solver", "raiser"):
        if now.get(k):
            now[k] = nm(now[k])
    return {**head, "changes": events[-60:], "changes_not_listed": max(0, len(events) - 60),
            **({"not_recorded_by_the_portal": notrec} if notrec else {}),
            **({"history_sources_missing": missing[:6]} if missing else {}),
            "note": "Oldest first. 'by' is who the portal recorded; 'change' is old -> new where it was recorded."}


TOOLS = [
    {"name": "audit_task_changes", "who": "all",
     "description": "Change history of ONE task (any FMS, support ticket ST-n, delegation DEL-..., checklist item, "
                    "MOM item): every recorded change of deadline (incl. PC follow-up revisions and MOM revision "
                    "dates), doer / solver reassignment, step, status and cancel - who, when, old -> new and remark. "
                    "For 'who changed the date of task 602', 'who reassigned ST-1234', 'who cancelled 387'.",
     "input_schema": {"type": "object", "properties": {
         "ref": {"type": "string", "description": "The task number as given, e.g. '602', 'ESTI-597', 'ST-1234', "
                                                  "'DEL-20261203-0001', 'CL-456', 'MOM 52'."},
         "hint": {"type": "string", "description": "Other words from the question (FMS, project, person)."},
         "kind": {"type": "string", "enum": ["", "fms", "ticket", "delegation", "checklist", "mom"]},
         "db": {"type": "string", "description": "FMS schema when a previous answer gave it."}},
         "required": ["ref"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "audit_task_changes":
        return changes(scope, args.get("ref"), args.get("hint") or "", args.get("kind") or "", args.get("db") or "")
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
