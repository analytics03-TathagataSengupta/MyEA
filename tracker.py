"""
"Where is my task?" (owner, 04-Dec-2026): anyone may ask the status of ANY
task by its id, in any FMS, or a delegation / support ticket / MOM item:
the current step, who has it now, since when, its deadline, and what comes
next. Bills (ERP Bill tokens, BWMS Billing Data) too. Read-only.

Changing a task stays as before: the step's doer (FMS Engine submitters) or
the full-access list may submit / complete it; only the full-access list may
cancel it (actions.py).
"""

import re
from datetime import datetime

import tasks

_LABEL = re.compile(r"^\s*([A-Za-z][A-Za-z0-9]*)\s*[-_ /#]?\s*(\d{1,8})\s*$")


def _codes_in(v):
    return [c for c in (x.strip().upper() for x in re.split(r"[,;\s]+", str(v or ""))) if re.fullmatch(r"AR\d{6}", c)]


def _lit(s):
    return "'" + re.sub(r"[^A-Za-z0-9 _\-/#.]", "", str(s)) + "'"


def _dur(since, until=None):
    if not since:
        return ""
    sec = int(((until or tasks.now().replace(tzinfo=None)) - since).total_seconds())
    if sec < 0:
        return ""
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    return (f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m")


def _fmt(dt):
    return dt.strftime("%d %b %Y %H:%M") if isinstance(dt, datetime) else (str(dt) if dt else "")


def _dt(v):
    return tasks._d(v) if v else None


# ── FMS ─────────────────────────────────────────────────────────────────────
def _fms_branch(db, cols, match_sql):
    if "task_id" not in cols:
        return None
    doer = next((c for c in tasks._FMS_DOER_COLS if c in cols), None)
    t = tasks._txt
    pick = lambda c: f"`{c}`" if c in cols else "NULL"  # noqa: E731
    name = next((f"`{c}`" for c in ("task_name", "task_details", "task") if c in cols), "NULL")
    where = match_sql(cols, name)
    if not where:
        return None
    return (f"SELECT {t(repr(db))} AS db, {t(pick('fms_name'))} AS fms, {t('`task_id`')} AS task_id, "
            f"{t(name)} AS task, {t(pick('current_stage'))} AS stage, {t(pick('status'))} AS status, "
            f"{pick('planned_end_time')} AS planned, {t(pick('project'))} AS project, "
            f"{t(f'`{doer}`' if doer else 'NULL')} AS doer, {pick('created_at')} AS created, "
            f"{pick('is_view') if 'is_view' in cols else '1'} AS live "
            f"FROM `{db}`.`tasks` WHERE {where}")


def _union(branches, limit=50):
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
            rows += tasks._q(" UNION ALL ".join(g), limit=limit)
        except tasks.mcp_client.NotConnected:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc)[:160])
    return rows, errors


def _find_fms(ref, fms_hint=""):
    ref = (ref or "").strip()
    m = _LABEL.match(ref)
    label = f"{m.group(1).upper()}-{m.group(2)}" if m else ""
    num = m.group(2) if m else (ref if ref.isdigit() else "")
    hint = re.sub(r"[^a-z0-9 ]", " ", (fms_hint or "").lower()).split()
    cols_by_db = tasks._fms_columns()
    dbs = sorted(cols_by_db)
    if hint:
        import guide
        keys = {h["fms_key"] for h in guide.fms_catalog(" ".join(hint))}
        task_dbs = {r["task_db"] for r in tasks._q(
            "SELECT task_db FROM alcovedb_2024.fms_definition WHERE fms_key IN ("
            + ",".join(_lit(k) for k in keys) + ")", limit=100)} if keys else set()
        dbs = [d for d in dbs if d in task_dbs or all(w in d.lower() for w in hint)] or dbs

    def match(cols, name):
        ors = []
        if label and name != "NULL":
            ors.append(f"UPPER(TRIM({tasks._txt(name)})) = {_lit(label)}")
        if num and (not label or hint):
            ors.append(f"`task_id` = {int(num)}")
        if not label and not num and name != "NULL" and len(ref) >= 4:
            ors.append(f"UPPER(TRIM({tasks._txt(name)})) = {_lit(ref.upper())}")
        return " OR ".join(ors)

    branches = [b for db in dbs if (b := _fms_branch(db, cols_by_db[db], match))]
    rows, errors = _union(branches)
    if not rows and label and not hint:          # "ESTI-581" may be task_id 581 with another label
        rows, errors2 = _union([b for db in dbs if (b := _fms_branch(
            db, cols_by_db[db], lambda c, n: f"`task_id` = {int(num)} AND UPPER(COALESCE({tasks._txt(n)},'')) "
                                             f"LIKE {_lit(m.group(1).upper() + '%')}" if n != 'NULL' else ""))])
        errors += errors2
    return rows, errors


def _defn_for(db, fms_name):
    defs = tasks._q("SELECT fms_id, fms_key, title, current_version FROM alcovedb_2024.fms_definition "
                    f"WHERE task_db = {_lit(db)} AND is_view = 1", limit=20)
    if len(defs) > 1 and fms_name:
        fn = re.sub(r"[^a-z0-9]", "", fms_name.lower())
        best = [d for d in defs if re.sub(r"[^a-z0-9]", "", d["title"].lower()) in fn
                or fn in re.sub(r"[^a-z0-9]", "", d["title"].lower())]
        defs = best or defs
    return defs[0] if defs else None


def _fms_detail(r, asker):
    db, tid, stage = r["db"], str(r["task_id"]), (r.get("stage") or "").strip()
    status = (r.get("status") or "").strip()
    out = {"kind": "FMS", "fms": r.get("fms") or db, "db": db, "task_id": tid, "task": r.get("task"),
           "project": r.get("project"), "status": status or None, "current_step": stage or None}
    if str(r.get("live")) in ("0", "False"):
        out["status"] = "Cancelled"
    d = _defn_for(db, r.get("fms"))
    names_needed = set(_codes_in(r.get("doer") or ""))
    step = None
    if d:
        out["fms"] = d["title"]
        out["fms_key"] = d["fms_key"]
        base = f"fms_id = {int(d['fms_id'])} AND version = {int(d.get('current_version') or 1)} AND COALESCE(is_view,1) = 1"
        if stage:
            st = tasks._q("SELECT step_code, title, tat_value, tat_unit, primary_emp_code, secondary_emp_codes "
                          f"FROM alcovedb_2024.fms_step WHERE {base} AND step_code = {_lit(stage)}", limit=1)
            step = st[0] if st else None
            titles = {x["step_code"]: x["title"] for x in tasks._q(
                f"SELECT step_code, title FROM alcovedb_2024.fms_step WHERE {base}", limit=200)}
            decs = tasks._q("SELECT label, to_step FROM alcovedb_2024.fms_step_decision "
                            f"WHERE {base} AND step_code = {_lit(stage)} ORDER BY sort", limit=20)
            nxt = ([f"{x['label']} → " + (f"{x['to_step']} {titles.get(x['to_step'], '')}".strip()
                                         if x.get("to_step") else "ends the task") for x in decs]
                   or [(f"{e['branch']}: " if e.get("branch") else "") + f"{e['to_step']} {titles.get(e['to_step'], '')}".strip()
                       for e in tasks._q("SELECT to_step, branch FROM alcovedb_2024.fms_edge "
                                         f"WHERE {base} AND from_step = {_lit(stage)} ORDER BY priority", limit=20)])
            if step:
                out["step_title"] = step.get("title")
                import guide
                t = guide._tat(step.get("tat_value"), step.get("tat_unit"))
                if t:
                    out["time_allowed"] = t
            if nxt:
                out["next"] = nxt
    try:
        last = tasks._q(f"SELECT MAX(actual_time) AS t FROM `{db}`.`task_updates` WHERE task_id = {int(tid)} "
                        f"AND to_stage = {_lit(stage)}", limit=1) if stage else []
        since = _dt(last[0]["t"]) if last and last[0].get("t") else None
    except Exception:  # noqa: BLE001 - not every FMS keeps task_updates
        since = None
    since = since or _dt(r.get("created"))
    names = tasks.names_for(sorted(names_needed)) if names_needed else {}
    doers = [names.get(c, c) for c in _codes_in(r.get("doer") or "")]
    if doers and status.lower() not in ("completed", "cancelled", "done"):
        out["with"] = ", ".join(doers)
    if since:
        out["at_this_step_since"] = _fmt(since)
        out["waiting"] = _dur(since)
    planned = _dt(r.get("planned"))
    if planned:
        out["deadline"] = _fmt(planned)
        if planned < tasks.now().replace(tzinfo=None) and (status or "").lower() == "pending":
            out["overdue_by"] = _dur(planned)
    if (out.get("status") or "").lower() in ("completed", "cancelled", "done", "complete"):
        for k in ("next", "waiting", "with", "time_allowed", "overdue_by"):
            out.pop(k, None)
        if "at_this_step_since" in out:
            out["finished"] = out.pop("at_this_step_since")
        out["can_submit"] = False
        return out
    out["can_submit"] = bool(asker.all_access or asker.me["emp_code"] in set(_codes_in(r.get("doer") or "")))
    return out


# ── delegation / ticket / MOM ───────────────────────────────────────────────
def _delegation(ref):
    rows = tasks._q("SELECT task_id, emp_code, task_name, status, final_complete_date, created_at, updated_at, "
                    "created_by, submit_count FROM alcovedb_2024.delegation_tasks "
                    f"WHERE task_id = {_lit(ref.upper())} ORDER BY id DESC", limit=1)
    if not rows:
        return None
    r = rows[0]
    n = tasks.names_for([c for c in (r["emp_code"], r.get("created_by")) if c])
    out = {"kind": "Delegation", "task_id": r["task_id"], "task": r["task_name"], "status": r["status"],
           "with": n.get(r["emp_code"], r["emp_code"]), "given_by": n.get(r.get("created_by"), r.get("created_by")),
           "deadline": _fmt(_dt(r.get("final_complete_date"))), "revisions": r.get("submit_count"),
           "created": _fmt(_dt(r.get("created_at")))}
    p = _dt(r.get("final_complete_date"))
    if p and r["status"] in ("Pending", "Revision") and p < tasks.now().replace(tzinfo=None):
        out["overdue_by"] = _dur(p)
    return out, r["emp_code"]


def _ticket(num):
    rows = tasks._q("SELECT id, raiser_emp_code, solver_emp_code, task_name, status, complete_date, "
                    "new_complete_date, extension_count, submitted_date, actual_time "
                    f"FROM alcovedb_2024.support_tickets WHERE id = {int(num)}", limit=1)
    if not rows:
        return None
    r = rows[0]
    n = tasks.names_for([c for c in (r["raiser_emp_code"], r["solver_emp_code"]) if c])
    due = _dt(r.get("new_complete_date")) or _dt(r.get("complete_date"))
    out = {"kind": "Support ticket", "task_id": f"ST-{r['id']}", "task": r["task_name"], "status": r["status"],
           "raised_by": n.get(r["raiser_emp_code"], r["raiser_emp_code"]),
           "with": n.get(r["solver_emp_code"], r["solver_emp_code"]), "deadline": _fmt(due),
           "extensions": r.get("extension_count"), "raised": _fmt(_dt(r.get("submitted_date")))}
    if r.get("actual_time"):
        out["closed"] = _fmt(_dt(r["actual_time"]))
    elif due and due < tasks.now().replace(tzinfo=None) and r["status"] in ("Pending", "Revision", "Re-Open"):
        out["overdue_by"] = _dur(due)
    return out, r["solver_emp_code"]


def _mom(num):
    rows = tasks._q("SELECT task_id, task, task_doer, emp_code, task_date, revision_date, status, meeting_name, "
                    f"actual_done_time, is_view FROM mom.tasks WHERE task_id = {int(num)}", limit=1)
    if not rows:
        return None
    r = rows[0]
    doer = r.get("task_doer") or r.get("emp_code")
    n = tasks.names_for([doer] if doer else [])
    out = {"kind": "MOM", "task_id": r["task_id"], "task": r["task"], "meeting": r.get("meeting_name"),
           "status": "Removed" if str(r.get("is_view")) == "0" else r["status"],
           "with": n.get(doer, doer), "deadline": str(r.get("revision_date") or r.get("task_date") or "")}
    if r.get("actual_done_time"):
        out["done"] = _fmt(_dt(r["actual_done_time"]))
    return out, doer


# ── Bills (ERP Bill tokens and BWMS "Billing Data" bills) ───────────────────
def _bills(ref):
    """Every bill whose ERP token number, BWMS bill number, transaction id or
    name is `ref`: where it is now (the open hand-off the Master Pending
    dashboard counts), and its trail. Bills move in the ERP / BWMS, not here."""
    t = tasks
    num = re.sub(r"\D", "", ref)
    # Bill no. (26-27/548), BWMS bill no., vendor / invoice (token name is
    # "VENDOR = INVOICE"), token id or transaction id.
    conds = [f"{t._txt(t.BILL_DESC)} = {_lit(ref)}", f"{t._txt('t.token_name')} = {_lit(ref)}"]
    if len(ref) >= 4:
        conds.append(f"{t._txt('t.token_name')} LIKE CONCAT('%= ', {_lit(ref)})")
    if num and len(num) <= 18 and num == re.sub(r"^(BILL|TOKEN|ERPB|ERP)[-\s#]*", "", ref.upper()):
        conds += [f"t.token_id = {int(num)}", f"t.transaction_id = {int(num)}"]
    key = t._txt(t.BILL_KEY)
    rows = t._q(f"""
        SELECT t.transaction_id, {key} AS bill_key, {t._txt(t.BILL_NO)} AS bill_no, {t._txt(t.BILL_NAME)} AS name,
               {t._txt('t.token_type')} AS type, {t._txt('t.project')} AS project,
               {t._txt('t.to_user_category')} AS stage, {t._txt('t.to_user')} AS to_user,
               UPPER(TRIM({t._txt('t.actual_emp_code')})) AS emp, {t._txt('t.remark')} AS remark,
               {t._txt('t.status_description')} AS erp_status, t.tdate, t.planned_time, t.actual_time,
               t.is_view, ({t.BILL_PENDING}) AS pending
          FROM bill_erp_data.task_updates t
          JOIN (SELECT DISTINCT {key} AS k FROM bill_erp_data.task_updates t
                 WHERE {' OR '.join(conds)}) m ON m.k = {key}
         ORDER BY bill_key, t.tdate, t.transaction_id
    """, database="bill_erp_data", limit=200)
    if not rows:
        return []
    names = t.names_for(sorted({r["emp"] for r in rows if r.get("emp")}))
    def who(r):  # shared audit logins are one desk, "Auditor", as on the dashboard
        tu = (r.get("to_user") or "").strip()
        return (names.get(r.get("emp")) or ("Auditor" if re.fullmatch(r"(external )?auditor\d*", tu.lower()) else tu)
                or "-")
    out = []
    for bill_key in dict.fromkeys(r["bill_key"] for r in rows):
        trail = [r for r in rows if r["bill_key"] == bill_key]
        last = trail[-1]
        bill_no = last.get("bill_no") or bill_key
        open_ = [r for r in trail if str(r.get("pending")) in ("1", "True")]
        x = {"kind": t.bill_group(last["transaction_id"]), "bill_no": bill_no, "task": last.get("name"),
             "type": last.get("type"), "project": last.get("project"), "erp_status": last.get("erp_status"),
             "trail": [f"{_fmt(_dt(r.get('tdate')))} → {r.get('stage') or '-'} ({who(r)})"
                       + (f", done {_fmt(_dt(r['actual_time']))}" if r.get("actual_time") else "")
                       for r in trail[-8:]]}
        if open_:
            c = open_[-1]
            since, due = _dt(c.get("tdate")), _dt(c.get("planned_time"))
            x.update({"status": "Pending", "current_step": c.get("stage"), "with": who(c),
                      "at_this_step_since": _fmt(since), "waiting": _dur(since), "deadline": _fmt(due),
                      **({"erp_remark": c["remark"]} if c.get("remark") else {})})
            if due and due < t.now():
                x["overdue_by"] = _dur(due)
        elif (last.get("stage") or "") == "Godown":
            x.update({"status": "At Godown (bill work finished; Godown files the paper bill)",
                      "with": who(last)})
        else:
            x.update({"status": "Not pending with anyone on the dashboard",
                      "last_step": last.get("stage"), "last_with": who(last)})
        out.append(x)
    return out[:8]


# ── entry point ─────────────────────────────────────────────────────────────
def task_status(scope, ref, kind="", fms_hint=""):
    ref = (ref or "").strip()
    if not ref or len(ref) > 60:
        raise tasks.ScopeError("Give the task id, e.g. ESTI-581, DEL-20261203-0001, ST-1234 or MOM 52.")
    kind = (kind or "").lower()
    up = ref.upper().replace(" ", "")
    me = scope.me["emp_code"]
    found = None
    if kind == "delegation" or up.startswith("DEL-") or re.fullmatch(r"T\d{6}", up):
        found = _delegation(up)
    elif kind in ("ticket", "support_ticket") or re.fullmatch(r"ST-?\d+", up):
        found = _ticket(re.sub(r"\D", "", up))
    elif kind == "mom" or re.fullmatch(r"MOM-?\d+", up):
        found = _mom(re.sub(r"\D", "", up))
    if found:
        out, owner = found
        owner = str(owner or "").strip().upper()
        out["can_change"] = bool(scope.all_access or owner == me)
        out["can_cancel"] = bool(scope.all_access)
        return {"found": 1, "tasks": [out]}
    if kind in ("delegation", "ticket", "support_ticket", "mom"):
        return {"found": 0, "note": f"No {kind} {ref}."}
    bill_note = {"note": "Bills move in the ERP / BWMS: the person it is with acts there. Anyone may see a "
                         "bill's status here."}
    if (kind in ("bill", "erp_bill", "billing") or re.match(r"^(BILL|TOKEN|ERPB)", up)
            or re.fullmatch(r"\d{2}-\d{2}/\d+", up)):          # ERP bill no., e.g. 26-27/548
        bills = _bills(re.sub(r"^(BILL|TOKEN|ERPB)[-#:]*", "", up) if kind not in ("bill", "erp_bill", "billing") else ref)
        if bills or kind:
            return {"found": len(bills), "tasks": bills, **bill_note} if bills else {"found": 0, "note": f"No bill {ref}."}
    rows, errors = _find_fms(ref, fms_hint)
    if not rows:
        try:
            bills = _bills(ref)
        except Exception:  # noqa: BLE001 - bills are a fallback here
            bills = []
        if bills:
            return {"found": len(bills), "tasks": bills, **bill_note}
        return {"found": 0, "note": f"No task {ref} in any FMS." + (" Some FMS could not be searched." if errors else ""),
                "hint": "Give the id as the dashboard shows it (e.g. ESTI-581), or add the FMS name."}
    if len(rows) > 8:
        return {"found": len(rows), "note": "Many FMS have a task with that number; which FMS?",
                "fms": sorted({r.get("fms") or r["db"] for r in rows})[:30]}
    details = [_fms_detail(r, scope) for r in rows]
    for x in details:
        x["can_cancel"] = bool(scope.all_access)
    return {"found": len(details), "tasks": details,
            "note": "Anyone may see a task's status. Only its current doer or the full-access team can "
                    "submit it; only the full-access team can cancel it."}
