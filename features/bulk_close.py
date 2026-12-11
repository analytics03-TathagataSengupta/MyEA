"""
Bulk close: one YES closes several checklist items, delegations or support
tickets ("Dutoi close koro", "Both mark complete", "Other 4 overdue
delegation I've already completed", "Mark all done").

daily_prepare_bulk_close picks the items (explicit ids, or a selection of the
asker's own: all_today / all_overdue / all_open), checks each with the same
rule as the single-item prepare_ tool in actions.py, and stages ONE action
listing what will be closed and what is skipped (and why).

On YES, each item is re-checked under FOR UPDATE (writes.tx) with that same
rule for the actor, then closed by the EXISTING single-item executor, so the
statements, history rows and notifications stay identical:
  checklist   actions._exec_checklist_done     (portal: own doer only,
              APP.py:11035 /update_checklist, :11086 /update_checklist_bulk)
  delegation  actions._exec_delegation_update  action Complete (doer, or full access)
  ticket      actions._exec_ticket_update      action Complete (raiser or solver,
              as the portal's /close_ticket; or full access)
The reply lists every item as done or refused with the reason.
"""

import logging
import re

import features
import tasks

log = logging.getLogger("features.bulk_close")

NAME = "bulk_close"
MAX_ITEMS = 50
KINDS = ("checklist", "delegation", "ticket")
SELECTS = ("ids", "all_today", "all_overdue", "all_open")
TICKET_OPEN = ("Pending", "Revision", "Re-Open")
DELEG_OPEN = ("Pending", "Revision")

PROMPT = ("- Several at once: daily_prepare_bulk_close(kind checklist / delegation / ticket) closes many with "
          "ONE YES: ids from your last list ('both', 'dutoi', 'these 4'), or select='all_today', "
          "'all_overdue' or 'all_open' (today + overdue) for the asker's own items. Each item is checked "
          "like the single close; the summary says what is skipped and why. Use it instead of several "
          "single prepare_ calls.")

TOOLS = [
    {"name": "daily_prepare_bulk_close",
     "description": "Stage closing several items with one YES: checklist items (mark done), delegations "
                    "(complete) or support tickets (close). Give ids (from get_tasks) or a selection of the "
                    "asker's own open items: all_today, all_overdue, all_open (= today's + overdue). Up to 50. "
                    "Returns the summary to read back; the asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": list(KINDS)},
         "select": {"type": "string", "enum": list(SELECTS),
                    "description": "'ids' (default when ids are given) or a selection."},
         "ids": {"type": "array", "items": {"type": "string"},
                 "description": "Checklist id, delegation task_id (e.g. T036741, DEL-...), ticket no. (1234 or ST-1234)."},
         "remarks": {"type": "string", "description": "Optional, for delegations / tickets."}},
         "required": ["kind"], "additionalProperties": False}},
]


def _clean_ids(kind, ids):
    out = []
    for x in ids or []:
        x = str(x or "").strip()
        if kind == "ticket":
            x = re.sub(r"(?i)^st-?", "", x)
        if kind in ("checklist", "ticket"):
            if not x.isdigit():
                raise tasks.ScopeError(f"'{x}' is not a {kind} number.")
        elif not re.fullmatch(r"[A-Za-z0-9\-]{1,40}", x):
            raise tasks.ScopeError(f"'{x}' is not a delegation id.")
        if x not in out:
            out.append(x)
    if not out:
        raise tasks.ScopeError("Give the ids, or a selection (all_today, all_overdue, all_open).")
    if len(out) > MAX_ITEMS:
        raise tasks.ScopeError(f"At most {MAX_ITEMS} at a time.")
    return out


def _lit(ids):
    return ",".join("'" + i + "'" for i in ids)          # ids validated by _clean_ids


def _window(select, col):
    t = tasks.now()
    day = f"{t:%Y-%m-%d}"
    start = f"{tasks.EM_START:%Y-%m-%d} 00:00:00"
    return {"all_today": f"{col} >= '{day} 00:00:00' AND {col} <= '{day} 23:59:59'",
            "all_overdue": f"{col} < '{t:%Y-%m-%d %H:%M:%S}' AND {col} >= '{start}'",
            "all_open": f"{col} <= '{day} 23:59:59' AND {col} >= '{start}'"}[select]


# ── reading the candidates (read-only path) ─────────────────────────────────
def _read(kind, select, ids, me):
    if kind == "checklist":
        cond = (f"c.id IN ({_lit(ids)})" if select == "ids" else
                f"UPPER(TRIM(c.EMP_ID)) = '{me}' AND c.actual_date IS NULL AND " + _window(select, "c.dates"))
        rows = tasks._q("SELECT c.id, UPPER(TRIM(c.EMP_ID)) AS emp, c.task_name AS task, c.dates AS due, "
                        f"c.actual_date FROM alcove_checklist.checklist_data c WHERE {cond} "
                        "ORDER BY c.dates, c.id", database="alcove_checklist", limit=MAX_ITEMS + 1)
        for r in rows:
            r["state"] = "done" if r.get("actual_date") not in (None, "", "None") else "open"
        return rows
    if kind == "delegation":
        inner = (f"task_id IN ({_lit(ids)})" if select == "ids" else f"emp_code IN ('{me}')")
        cond = "1=1" if select == "ids" else (
            "d.status IN ('Pending','Revision') AND UPPER(TRIM(d.emp_code)) = '" + me + "' AND "
            + _window(select, tasks._DELEG_PLAN))
        rows = tasks._q("SELECT d.task_id AS id, d.id AS row_id, UPPER(TRIM(d.emp_code)) AS emp, "
                        f"d.task_name AS task, d.status, {tasks._DELEG_PLAN} AS due "
                        "FROM alcovedb_2024.delegation_tasks d JOIN (SELECT MAX(id) AS mid FROM "
                        f"alcovedb_2024.delegation_tasks WHERE {inner} GROUP BY task_id) L ON L.mid = d.id "
                        f"WHERE {cond} ORDER BY due", limit=MAX_ITEMS + 1)
        for r in rows:
            r["state"] = "open" if r.get("status") in DELEG_OPEN else str(r.get("status") or "closed")
        return rows
    cond = (f"s.id IN ({','.join(ids)})" if select == "ids" else
            f"UPPER(TRIM(s.solver_emp_code)) = '{me}' AND s.status IN ('Pending','Revision','Re-Open') AND "
            + _window(select, tasks._ST_PLAN))
    rows = tasks._q("SELECT s.id, UPPER(TRIM(s.solver_emp_code)) AS emp, UPPER(TRIM(s.raiser_emp_code)) AS raiser, "
                    f"s.task_name AS task, s.status, {tasks._ST_PLAN} AS due FROM alcovedb_2024.support_tickets s "
                    f"WHERE {cond} ORDER BY due", limit=MAX_ITEMS + 1)
    for r in rows:
        r["state"] = "open" if r.get("status") in TICKET_OPEN else str(r.get("status") or "closed")
    return rows


def _may(kind, row, actor, full):
    """The single-item rule of actions.prepare_*: None if allowed, else why not."""
    if full:
        return None
    if kind == "ticket":
        return None if actor in (row.get("emp"), row.get("raiser")) else "not yours (only its raiser or solver can close it)"
    return None if row.get("emp") == actor else "not yours (only its doer can close it)"


def _label(kind, i):
    return {"checklist": f"#{i}", "delegation": str(i), "ticket": f"ST-{i}"}[kind]


def prepare(scope, phone, kind, select="", ids=None, remarks=""):
    if kind not in KINDS:
        raise tasks.ScopeError("kind must be checklist, delegation or ticket.")
    select = (select or ("ids" if ids else "")).strip().lower()
    if select not in SELECTS:
        raise tasks.ScopeError("Give the ids, or select all_today, all_overdue or all_open.")
    me = tasks._code(scope.me["emp_code"])
    ids = _clean_ids(kind, ids) if select == "ids" else []
    rows = _read(kind, select, ids, me)
    more = len(rows) > MAX_ITEMS
    rows = rows[:MAX_ITEMS]
    by = {str(r["id"]): r for r in rows}
    ok, skipped = [], []
    for i in (ids or list(by)):
        r = by.get(i)
        why = ("not found" if not r else
               f"already {'done' if r['state'] == 'done' else r['state']}" if r["state"] != "open" else
               _may(kind, r, me, scope.all_access))
        if why:
            skipped.append((i, (r or {}).get("task"), why))
        else:
            ok.append(i)
    if not ok:
        if not ids:
            return {"nothing_to_close": True,
                    "note": f"No open {kind} items of yours for {select.replace('_', ' ')}."}
        raise tasks.ScopeError("Nothing to close: " + "; ".join(f"{_label(kind, i)} {why}" for i, _t, why in skipped))
    verb = {"checklist": "Mark done", "delegation": "Complete", "ticket": "Close"}[kind]
    noun = {"checklist": "checklist item(s)", "delegation": "delegation(s)", "ticket": "support ticket(s)"}[kind]
    lines = [f"{verb} {len(ok)} {noun}:"]
    for i in ok:
        r = by[i]
        due = tasks._d(r.get("due"))
        who = "" if r.get("emp") == me else f" [{r.get('emp')}]"
        lines.append(f"• {_label(kind, i)}: {str(r.get('task') or '')[:70]}"
                     + (f" (due {due:%d %b %H:%M})" if due else "") + who)
    if skipped:
        lines.append("Skipped:")
        lines += [f"• {_label(kind, i)}{(' ' + str(t)[:40]) if t else ''}: {why}" for i, t, why in skipped]
    if more:
        lines.append(f"(Only the first {MAX_ITEMS}; ask again for the rest.)")
    remarks = (remarks or "").strip()[:1000]
    if remarks and kind != "checklist":
        lines.append(f"• Remarks: {remarks}")
    params = {"kind": kind, "ids": ok, "remarks": remarks if kind != "checklist" else ""}
    out = features.propose(phone, NAME, "close", params, "\n".join(lines), me)
    out["will_close"] = len(ok)
    out["skipped"] = len(skipped)
    return out


def run(scope, phone, name, args, state):
    if name == "daily_prepare_bulk_close":
        return prepare(scope, phone, args.get("kind"), args.get("select") or "", args.get("ids"),
                       args.get("remarks") or "")
    raise tasks.ScopeError("Unknown tool.")


# ── execute (after YES) ─────────────────────────────────────────────────────
def _recheck(kind, i, actor, full):
    """Re-reads the item under FOR UPDATE. (None, extra) when allowed, else (why, None)."""
    import writes
    with writes.tx() as cur:
        if kind == "checklist":
            cur.execute("SELECT id, UPPER(TRIM(EMP_ID)) AS emp, actual_date FROM alcove_checklist.checklist_data "
                        "WHERE id = %s FOR UPDATE", (i,))
            r = cur.fetchone()
            if not r:
                return "not found", None
            if r.get("actual_date"):
                return "already done", None
        elif kind == "delegation":
            cur.execute("SELECT id, UPPER(TRIM(emp_code)) AS emp, status FROM alcovedb_2024.delegation_tasks "
                        "WHERE task_id = %s ORDER BY id DESC LIMIT 1 FOR UPDATE", (i,))
            r = cur.fetchone()
            if not r:
                return "not found", None
            if r.get("status") not in DELEG_OPEN:
                return f"already {r.get('status')}", None
        else:
            cur.execute("SELECT id, status, UPPER(TRIM(raiser_emp_code)) AS raiser, "
                        "UPPER(TRIM(solver_emp_code)) AS emp FROM alcovedb_2024.support_tickets "
                        "WHERE id = %s FOR UPDATE", (int(i),))
            r = cur.fetchone()
            if not r:
                return "not found", None
            if r.get("status") not in TICKET_OPEN:
                return f"already {r.get('status')}", None
    why = _may(kind, r, actor, full)
    return (why, None) if why else (None, r)


def _close_one(kind, i, row, actor, remarks):
    import actions
    if kind == "checklist":
        msg = actions._exec_checklist_done({"ids": [str(i)]}, actor)
        if str(msg).startswith("0 "):
            return False, "already done"
        return True, "done (delayed)" if "delayed" in str(msg) else "done"
    if kind == "delegation":
        actions._exec_delegation_update({"row": row["id"], "task_id": i, "action": "Complete",
                                         "remarks": remarks}, actor)
        return True, "completed"
    actions._exec_ticket_update({"id": int(i), "action": "Complete", "remarks": remarks}, actor)
    return True, "closed"


def _close(params, actor, phone):
    import access
    import writes
    kind = params.get("kind")
    if kind not in KINDS:
        return "Not saved: unknown kind."
    full = access.is_full_access({actor}, re.sub(r"\D", "", phone or ""))
    lines, n_ok = [], 0
    for i in params.get("ids") or []:
        label = _label(kind, i)
        try:
            why, row = _recheck(kind, i, actor, full)
            if why:
                lines.append(f"❌ {label}: {why}")
                continue
            ok, what = _close_one(kind, i, row, actor, params.get("remarks") or "")
            n_ok += ok
            lines.append(f"{'✅' if ok else '❌'} {label}: {what}")
        except (writes.WriteError, tasks.ScopeError) as exc:
            lines.append(f"❌ {label}: {exc}")
        except Exception as exc:  # noqa: BLE001 - one item must not stop the rest
            log.exception("bulk close %s %s failed", kind, i)
            lines.append(f"❌ {label}: failed ({str(exc)[:80]})")
    n = len(params.get("ids") or [])
    return f"{n_ok} of {n} done, {n - n_ok} refused.\n" + "\n".join(lines)


ACTIONS = {"close": _close}
JOBS = []
