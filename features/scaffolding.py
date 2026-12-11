"""
Scaffolding requisitions (New Intrasite V2/scaffolding_stages.py, the
/scaffolding stage-update system that replaced APP.py's /scaffolding_* pages;
APP.py:20413 redirects the old dashboard there).

Stages of requisition_issue.tasks (scaffolding_stages.py:5-21):
  APPROVAL -> ISSUE -> RECEIVE -> MERGE (repair / painting / scrap) -> GOOD -> DONE,
  or REJECTED; each of approval, issue and receive is due 1 working day
  (8.5 working hours, 10:00-18:30, no Sundays / holidays) after the previous one.

The pure rules (stage, deadlines, quantities, photo check, the approver
lists) come from an unchanged copy of the portal module,
vendor/intrasite/scaffolding_stages.py, so they cannot drift.

Who may do what (as on the portal):
  * see every requisition and the stock: anyone signed in
    (scaffolding_stages.py:387 dashboard has no per-user filter);
  * raise a requisition: anyone who is not view-only
    (scaffolding_stages.py:476-481; view_only = fms_actions_blocked, APP.py:39489,
    which blocks nobody while FMS_ADMINS_CAN_ACT, APP.py:33338);
  * approve / reject, issue (part or complete), receive: SCAFF_APPROVERS only
    (scaffolding_stages.py:556, 590, 651). Issue and Receive need a photo
    (scaffolding_stages.py:600, 656): the asker's last WhatsApp photo.
Merge-stock sorting (SCAFF_SORTERS) and the Good Stock approval
(SCAFF_GOOD_APPROVERS) stay on the portal.
"""

import importlib.util
import logging
import re
import secrets
from datetime import date, datetime
from pathlib import Path

import features
import tasks

log = logging.getLogger("features.scaffolding")

NAME = "scaffolding"
PROMPT = ("- Scaffolding: scaffolding_list (requisitions, stage, deadline), scaffolding_stock (stock by material "
          "and what is out on site by location); raise one with scaffolding_options then "
          "prepare_scaffolding_requisition; approvers approve / issue / receive with the prepare_scaffolding_* "
          "tools (issue and receive need a photo sent on WhatsApp first).")

_VENDOR = Path(__file__).resolve().parent.parent / "vendor" / "intrasite" / "scaffolding_stages.py"


def _load_portal_module():
    spec = importlib.util.spec_from_file_location("intrasite_scaffolding_stages", _VENDOR)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


S = _load_portal_module()          # the portal's own pure helpers and lists
T = S.T                            # requisition_issue.tasks

# APP.py:33201 / 33338 / 33341: view_only(emp) = fms_actions_blocked(emp)
FMS_VIEW_CANCEL_ONLY = {"AR000623", "AR000773", "AR000367", "AR002251", "AR002252", "AR001982", "AR002219"}
FMS_ADMINS_CAN_ACT = True


def _mine(scope):
    return {scope.me["emp_code"], *scope.me.get("aliases", [])}


def view_only(code):
    return (not FMS_ADMINS_CAN_ACT) and str(code or "").strip().upper() in FMS_VIEW_CANCEL_ONLY


def _can_raise(scope):
    return not any(view_only(c) for c in _mine(scope))


def _approver_code(scope):
    """The asker's code that is a SCAFF_APPROVER (directors hold several codes)."""
    return next((c for c in sorted(_mine(scope)) if c in S.SCAFF_APPROVERS), None)


def _is_approver(scope):
    return _approver_code(scope) is not None


# ── reads ───────────────────────────────────────────────────────────────────
def _date(v):
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    d = tasks._d(v)
    return d.date() if d else None


def _holidays():
    return {d for d in (_date(r.get("holiday_date")) for r in
                        tasks._q("SELECT holiday_date FROM requisition_issue.holidays",
                                 database="requisition_issue", limit=2000)) if d}


def _fmt(dt):
    return dt.strftime("%d %b %Y %H:%M") if isinstance(dt, datetime) else (str(dt) if dt else None)


_COLS = ("t.task_id, t.issue_to, t.department, t.location_of_use, t.date_of_return_of_materials, t.materials_name, "
         "t.quantity, t.unit, t.current_stage, t.status, t.created_at, t.created_emp_id, t.hod_emp_code, "
         "t.approved_by_emp_code, t.issue_qty, t.step2_timestamp, t.step3_timestamp, t.step3_remarks, "
         "t.step4_RECEIVED_QTY, t.step4_RECEIVED_DATE, t.merge_stock, t.repair_required, t.painting_required, "
         "t.scrap_material, t.merge_status, alcovedb_2024.emp_name(t.created_emp_id) AS raised_by, "
         "alcovedb_2024.emp_name(t.approved_by_emp_code) AS approved_by_name, "
         "alcovedb_2024.emp_name(t.hod_emp_code) AS hod_name")


def _annotate(r, hol, now):
    """scaffolding_stages.py:401-433 (the dashboard's per-row stage, qtys, deadline)."""
    for k in ("created_at", "step3_timestamp"):
        r[k] = tasks._d(r.get(k))
    st = S.derive_stage(r)
    issued, rec = S._qty(r.get("issue_qty")), S._qty(r.get("step4_RECEIVED_QTY"))
    legacy = (r.get("current_stage") or "").strip().upper() not in S.NEW_STAGES
    out = {"id": int(r["task_id"]), "stage": st, "stage_label": dict(S.STAGES).get(st, st),
           "material": (r.get("materials_name") or "").strip(), "qty": S._qty(r.get("quantity")),
           "unit": r.get("unit"), "issued": issued, "received": rec,
           "to_issue": max(0, S._qty(r.get("quantity")) - issued), "to_receive": max(0, issued - rec),
           "issue_to": r.get("issue_to"), "location": r.get("location_of_use"), "department": r.get("department"),
           "return_by": str(_date(r.get("date_of_return_of_materials")) or "") or None,
           "raised_by": r.get("raised_by") or r.get("created_emp_id"), "raised_at": _fmt(r.get("created_at")),
           "hod": r.get("hod_name"), "approved_by": r.get("approved_by_name")}
    if rec:
        out["good_stock"] = max(0, rec - S._qty(r.get("scrap_material"))) if legacy else S.good_stock(r)
    if not legacy:
        for k in ("merge_stock", "repair_required", "painting_required", "scrap_material"):
            if S._qty(r.get(k)):
                out[k] = S._qty(r.get(k))
        if S._qty(r.get("merge_status")):
            out["awaiting_good_stock_approval"] = S._qty(r.get("merge_status"))
    if st == "REJECTED" and r.get("step3_remarks"):
        out["reject_remark"] = r["step3_remarks"]
    planned, txt = None, ""
    try:
        if st == "APPROVAL" and r.get("created_at"):
            planned = S.add_work_hours(r["created_at"], S.TAT_HOURS, hol)
            txt = S._status(planned, None, now)[0]
        elif st == "ISSUE" and r.get("step3_timestamp"):
            planned = S.add_work_hours(r["step3_timestamp"], S.TAT_HOURS, hol)
            txt = S._status(planned, None, now)[0]
        elif st in ("RECEIVE", "DONE"):
            issued_at = S._last_time(r.get("step2_timestamp"))
            if issued_at:
                planned = S.add_work_hours(S.receive_start(issued_at, _date(r.get("date_of_return_of_materials"))),
                                           S.TAT_HOURS, hol)
                done_at = S._last_time(r.get("step4_RECEIVED_DATE")) if st == "DONE" else None
                if st == "RECEIVE" or done_at:
                    txt = S._status(planned, done_at, now)[0]
    except Exception:  # noqa: BLE001 - as on the portal, a bad date just shows no deadline
        planned = None
    if planned:
        out["deadline"] = _fmt(planned)
        out["deadline_status"] = txt
    return {k: v for k, v in out.items() if v not in (None, "")}


def list_requisitions(scope, mine=False, stage="", task_id=None):
    where = ["t.is_view = 1"]
    if task_id:
        where.append(f"t.task_id = {int(task_id)}")
    if mine:
        where.append(f"UPPER(TRIM(t.created_emp_id)) IN ({tasks._in_list(_mine(scope))})")
    rows = tasks._q(f"SELECT {_COLS} FROM {T} t WHERE {' AND '.join(where)} ORDER BY t.task_id DESC",
                    database="requisition_issue", limit=400)
    hol, now = _holidays(), tasks.now().replace(tzinfo=None)
    items = [_annotate(dict(r), hol, now) for r in rows]
    counts = {k: 0 for k, _ in S.STAGES}
    for x in items:                       # scaffolding_stages.py:436-441 (MERGE / GOOD tabs go by qty)
        for k, _l in S.STAGES:
            if (any(x.get(q) for q in ("merge_stock", "repair_required", "painting_required")) if k == "MERGE"
                    else bool(x.get("awaiting_good_stock_approval")) if k == "GOOD" else x["stage"] == k):
                counts[k] += 1
    st = (stage or "").strip().upper()
    if st:
        if st not in counts:
            raise tasks.ScopeError("Stage: APPROVAL, ISSUE, RECEIVE, MERGE, GOOD, DONE or REJECTED.")
        items = [x for x in items if (any(x.get(q) for q in ("merge_stock", "repair_required", "painting_required"))
                                      if st == "MERGE" else bool(x.get("awaiting_good_stock_approval"))
                                      if st == "GOOD" else x["stage"] == st)]
    if task_id and not items:
        raise tasks.ScopeError(f"No scaffolding requisition #{int(task_id)}.")
    return {"as_of": now.strftime("%d %b %Y %H:%M"), "counts": {dict(S.STAGES)[k]: v for k, v in counts.items()},
            "requisitions": items[:50], "not_listed": max(0, len(items) - 50),
            "you_can": ("approve, issue and receive" if _is_approver(scope) else "raise requisitions and follow them"),
            "approvers": "Gourab Chakraborty, Sonu Kumar Yadav"}


def stock(scope, material=""):
    """scaffolding_stages.py:243-279 stock_rows (+ what is still out on site, by location)."""
    base = tasks._q("SELECT materials_name, opening_qty, as_of FROM requisition_issue.material_stock_opening "
                    "ORDER BY materials_name", database="requisition_issue", limit=500)
    rows = tasks._q(f"SELECT TRIM(materials_name) AS m, created_at, location_of_use AS loc, IFNULL(issue_qty,0) AS iss, "
                    f"IFNULL(step4_RECEIVED_QTY,0) AS rec, IFNULL(merge_stock,0) AS mrg, IFNULL(repair_required,0) AS rep, "
                    f"IFNULL(painting_required,0) AS pai, IFNULL(scrap_material,0) AS scr, IFNULL(merge_status,0) AS okq "
                    f"FROM {T} WHERE is_view = 1", database="requisition_issue", limit=5000)
    want = re.sub(r"\s+", " ", (material or "").strip().lower())
    out, on_site = [], {}
    for b in base:
        m, as_of = str(b["materials_name"]).strip(), _date(b.get("as_of"))
        if want and want not in m.lower():
            continue
        x = dict(material=m, counted=S._qty(b.get("opening_qty")), counted_on=str(as_of) if as_of else None,
                 issued=0, on_site=0, merge=0, repair=0, painting=0, scrap=0, awaiting=0, good=0)
        for t in rows:
            created = tasks._d(t.get("created_at"))
            if t["m"] != m or (as_of and created and created.date() < as_of):
                continue
            iss, rec, mrg, rep, pai, scr, okq = (S._qty(t[k]) for k in ("iss", "rec", "mrg", "rep", "pai", "scr", "okq"))
            x["issued"] += iss
            x["on_site"] += max(0, iss - rec)
            x["merge"] += mrg
            x["repair"] += rep
            x["painting"] += pai
            x["scrap"] += scr
            x["awaiting"] += okq
            x["good"] += max(0, rec - mrg - rep - pai - scr - okq)
            if iss - rec > 0:
                loc = (t.get("loc") or "-").strip()
                on_site.setdefault(loc, {}).setdefault(m, 0)
                on_site[loc][m] += iss - rec
        x["available"] = x["counted"] - x["issued"] + x["good"]
        out.append(x)
    if want and not out:
        raise tasks.ScopeError(f"No stocked scaffolding material matches '{material}'.")
    return {"stock": out[:60], "out_on_site_by_location": [
                {"location": loc, "materials": [{"material": k, "qty": v} for k, v in sorted(mats.items())]}
                for loc, mats in sorted(on_site.items())],
            "note": "Available = counted on the opening date - issued since + Good Stock back (portal Stock tab)."}


# ── raise ───────────────────────────────────────────────────────────────────
def _options():
    """The New Scaffolding form's lists (scaffolding_stages.py:443-463)."""
    dd = tasks._q("SELECT issue_to, department, location_of_use, materials_name, unit "
                  "FROM requisition_issue.dropdown_master", database="requisition_issue", limit=2000)
    mats = [str(r["materials_name"]).strip() for r in tasks._q(
        "SELECT materials_name FROM requisition_issue.material_stock_opening ORDER BY materials_name",
        database="requisition_issue", limit=500)]
    units = list(S.UOMS)
    for x in dd:
        for u in str(x.get("unit") or "").split(","):
            if u.strip() and u.strip() not in units:
                units.append(u.strip())
    hods = tasks._q("SELECT DISTINCT TRIM(h.Emp_Code) AS c, TRIM(h.Person_Accountable) AS n "
                    "FROM alcovedb_2024.employee_master e JOIN alcovedb_2024.employee_master h "
                    "ON h.Emp_Code = TRIM(e.HOD_ID) COLLATE utf8mb4_general_ci "
                    "WHERE e.STATUS = 'ACTIVE' AND h.STATUS = 'ACTIVE' ORDER BY n", limit=500)
    return {"issue_to": sorted({x["issue_to"] for x in dd if x.get("issue_to")}),
            "department": sorted({x["department"] for x in dd if x.get("department")}),
            "location": sorted({x["location_of_use"] for x in dd if x.get("location_of_use")}),
            "material": mats or sorted({x["materials_name"] for x in dd if x.get("materials_name")}),
            "unit": units, "hod": {r["c"].upper(): r["n"] for r in hods if r.get("c")}}


def _pick(value, options, what):
    v = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    if not v:
        raise tasks.ScopeError(f"{what} is required. Options: " + "; ".join(list(options)[:25]))
    exact = [o for o in options if re.sub(r"\s+", " ", o).strip().lower() == v]
    if exact:
        return exact[0]
    part = [o for o in options if v in o.lower()]
    if len(part) == 1:
        return part[0]
    shown = part or list(options)
    raise tasks.ScopeError(f"{what} '{value}' is {'ambiguous' if part else 'not on the list'}. "
                           f"Options: " + "; ".join(shown[:25]) + (" …" if len(shown) > 25 else ""))


def prepare_requisition(scope, phone, args):
    if not _can_raise(scope):
        raise tasks.ScopeError("View-only users cannot raise a scaffolding requisition.")
    o = _options()
    issue_to = _pick(args.get("issue_to"), o["issue_to"], "Issue To")
    dept = _pick(args.get("department"), o["department"], "Department")
    loc = _pick(args.get("location_of_use"), o["location"], "Location of Use")
    h = str(args.get("hod") or "").strip()
    if h.upper() in o["hod"]:
        hod = h.upper()
    else:
        name = _pick(h, sorted(o["hod"].values()), "HOD")
        hod = next(c for c, n in o["hod"].items() if n == name)
    try:
        ret = datetime.strptime(str(args.get("return_date") or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        raise tasks.ScopeError("Date of return of materials: give it as YYYY-MM-DD.")
    items = []
    for it in (args.get("items") or [])[:20]:
        m = _pick(it.get("material"), o["material"], "Material")
        try:
            q = int(float(it.get("qty")))
        except (TypeError, ValueError):
            q = 0
        if q <= 0:
            raise tasks.ScopeError(f"Quantity for {m} must be a whole number of at least 1.")
        u = _pick(it.get("unit"), o["unit"], "Unit")
        items.append({"material": m, "qty": q, "unit": u})
    if not items:
        raise tasks.ScopeError("Add at least one material (name, quantity and unit).")
    me = scope.me["emp_code"]
    params = {"issue_to": issue_to, "department": dept, "hod": hod, "location": loc,
              "return_date": ret.isoformat(), "items": items, "me": me}
    summary = ("New scaffolding requisition\n"
               f"• Issue to: {issue_to}\n• Department: {dept}\n• HOD: {o['hod'].get(hod, hod)}\n"
               f"• Location of use: {loc}\n• Return by: {ret:%d %b %Y}\n"
               + "\n".join(f"• {i['material']}: {i['qty']} {i['unit']}" for i in items)
               + "\nIt goes to Gourab Chakraborty / Sonu Kumar Yadav for approval (due in 1 working day).")
    return features.propose(phone, NAME, "create", params, summary, me)


def _exec_create(p, actor, phone):
    """scaffolding_stages.py:473-517 create(): one row per material, stage APPROVAL."""
    import writes
    if view_only(actor):
        raise writes.WriteError("View-only users cannot raise a scaffolding requisition.")
    now = tasks.now().replace(tzinfo=None, microsecond=0)
    made = []
    with writes.tx() as cur:
        planned = S.add_work_hours(now, S.TAT_HOURS, S._holidays(cur))
        for it in p["items"]:
            q = int(it["qty"])
            if not it["material"] or q <= 0:
                continue
            cur.execute(f"""INSERT INTO {T}
                (issue_to, department, hod_emp_code, location_of_use, date_of_return_of_materials,
                 materials_name, quantity, unit, current_stage, status,
                 emp_id, created_at, created_emp_id, planned_end_time, is_view)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'APPROVAL','Submitted',%s,%s,%s,%s,1)""",
                        (p["issue_to"], p["department"], p["hod"] or None, p["location"], p["return_date"] or None,
                         it["material"], q, it["unit"], actor, now, actor, planned))
            made.append(cur.lastrowid)
    return (f"Requisition raised: #{', #'.join(map(str, made))} - pending approval "
            f"(due {planned:%d %b %H:%M}).")


# ── approve / issue / receive (SCAFF_APPROVERS) ─────────────────────────────
def _one(scope, tid, want_stage):
    rows = tasks._q(f"SELECT * FROM {T} WHERE is_view = 1 AND task_id = {int(tid)}",
                    database="requisition_issue", limit=1)
    if not rows:
        raise tasks.ScopeError(f"No scaffolding requisition #{int(tid)}.")
    r = dict(rows[0])
    st = S.derive_stage(r)
    if st != want_stage:
        raise tasks.ScopeError(f"#{int(tid)} is not pending {want_stage.lower()} (it is at {st}).")
    return r


def _what(r):
    return f"#{r['task_id']} {str(r.get('materials_name') or '').strip()} ({r.get('location_of_use') or '-'})"


def prepare_approval(scope, phone, tid, decision, remark=""):
    code = _approver_code(scope)
    if not code:
        raise tasks.ScopeError("Only the scaffolding approvers can approve.")
    d = (decision or "").strip().lower()
    if d not in ("approve", "reject"):
        raise tasks.ScopeError("Decision: approve or reject?")
    r = _one(scope, tid, "APPROVAL")
    remark = (remark or "").strip()[:500]
    if d == "reject" and not remark:
        raise tasks.ScopeError("Give a reason for rejecting.")
    summary = (f"{'Approve' if d == 'approve' else 'Reject'} scaffolding requisition {_what(r)}: "
               f"{S._qty(r.get('quantity'))} {r.get('unit') or ''}".strip()
               + (f"\n• Remark: {remark}" if remark else "")
               + ("\nNext: issue within 1 working day." if d == "approve" else ""))
    return features.propose(phone, NAME, "approve", {"id": int(tid), "decision": d, "remark": remark},
                            summary, code)


def _log(cur, tid, frm, to, remark, actor, now):
    """scaffolding_stages.py:539-545 _log (best effort, as on the portal)."""
    try:
        cur.execute("""INSERT INTO requisition_issue.task_updates (task_id, from_stage, to_stage, remark, emp_id, actual_time)
                       VALUES (%s,%s,%s,%s,%s,%s)""", (tid, frm, to, (remark or "")[:500], actor, now))
    except Exception:  # noqa: BLE001
        log.warning("scaffolding task_updates log failed for #%s", tid)


def _exec_approve(p, actor, phone):
    """scaffolding_stages.py:553-586 approve()."""
    import writes
    if actor not in S.SCAFF_APPROVERS:
        raise writes.WriteError("Only the scaffolding approvers can approve.")
    tid, remark = int(p["id"]), p.get("remark") or ""
    now = tasks.now().replace(tzinfo=None, microsecond=0)
    with writes.tx() as cur:
        t = S._load(cur, tid)
        if not t or S.derive_stage(t) != "APPROVAL":
            raise writes.WriteError("Not saved: this requisition is not pending approval any more.")
        if p["decision"] == "reject":
            cur.execute(f"""UPDATE {T} SET current_stage='REJECTED', status='Rejected', step3_CHECKED_STATUS='Rejected',
                            step3_remarks=%s, step3_timestamp=%s, approved_by_emp_code=%s WHERE task_id=%s""",
                        (remark, now, actor, tid))
            _log(cur, tid, "APPROVAL", "REJECTED", remark, actor, now)
            return f"#{tid} rejected."
        cur.execute(f"""UPDATE {T} SET current_stage='ISSUE', status='Approved', approved_by_emp_code=%s,
                        step3_CHECKED_STATUS='Approved', step3_timestamp=%s, step3_remarks=%s WHERE task_id=%s""",
                    (actor, now, remark or None, tid))
        _log(cur, tid, "APPROVAL", "ISSUE", remark, actor, now)
    return f"#{tid} approved - pending issue."


def _need_photo(phone):
    import actions
    if not actions._media(phone):
        raise tasks.ScopeError("A photo is mandatory for issue and receive (as on the portal): send the photo "
                               "on WhatsApp first, then ask again.")


def prepare_issue(scope, phone, tid, qty=0, complete=False, remark=""):
    code = _approver_code(scope)
    if not code:
        raise tasks.ScopeError("Only Gourab Chakraborty / Sonu Kumar Yadav can issue scaffolding.")
    r = _one(scope, tid, "ISSUE")
    issued, total = S._qty(r.get("issue_qty")), S._qty(r.get("quantity"))
    try:
        qty = int(float(qty or 0))
    except (TypeError, ValueError):
        qty = 0
    if qty < 0 or issued + qty > total:
        raise tasks.ScopeError(f"Issue qty must be between 0 and {total - issued}.")
    if qty == 0 and not (complete and issued > 0):
        raise tasks.ScopeError("Enter the qty issued.")
    _need_photo(phone)
    done = issued + qty >= total or bool(complete)
    summary = (f"Issue scaffolding {_what(r)}\n• Issue now: {qty} (issued so far {issued} of {total})\n"
               + ("• Issue complete: moves to Pending Receive\n" if done else f"• {total - issued - qty} still to issue\n")
               + "• Photo: the one you just sent" + (f"\n• Remark: {remark.strip()[:500]}" if remark.strip() else ""))
    return features.propose(phone, NAME, "issue", {"id": int(tid), "qty": qty, "complete": bool(complete),
                                                   "remark": remark.strip()[:500]}, summary, code)


def _photo(phone):
    """The asker's last WhatsApp photo, checked like _read_photo (scaffolding_stages.py:335-348)."""
    import actions
    import whatsapp
    import writes
    m = actions._media(phone)
    if not m:
        raise writes.WriteError("The photo you sent has expired; send it again.")
    data, _mime = whatsapp.download_media(m["msg"])
    if len(data) > S.MAX_PHOTO:
        raise writes.WriteError("The photo is too large (15 MB at most).")
    kind = S._photo_kind(data)
    if not kind:
        raise writes.WriteError("Send a JPG, PNG or WEBP photo.")
    return data, kind


def _s3_put(path, data, content_type):
    """APP.py:530 s3_upload_bytes: key = S3_PREFIX/path in the intrasite bucket."""
    import attachments
    s3, cfg = attachments._client("intrasite")
    prefix = (cfg.get("prefix") or "").strip("/")
    s3.put_object(Bucket=cfg["bucket"], Key=(prefix + "/" if prefix else "") + path, Body=data,
                  ContentType=content_type)


def _store_photo(cur, material, data, kind, actor, tid, stage, now):
    """scaffolding_stages.py:351-358 _store_photo (the table already exists: no CREATE here)."""
    path = f"{S.PHOTO_DIR}/{secrets.token_hex(12)}.{kind[0]}"
    _s3_put(path, data, kind[1])
    cur.execute(f"""INSERT INTO {S.PHOTO_TABLE} (materials_name, s3_path, content_type, size, uploaded_by, uploaded_at, task_id, stage)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (material, path, kind[1], len(data), actor, now, tid, stage))


def _exec_issue(p, actor, phone):
    """scaffolding_stages.py:589-634 issue()."""
    import writes
    if actor not in S.SCAFF_APPROVERS:
        raise writes.WriteError("Only Gourab Chakraborty / Sonu Kumar Yadav can issue scaffolding.")
    data, kind = _photo(phone)
    tid, qty, complete, remark = int(p["id"]), int(p["qty"]), bool(p.get("complete")), p.get("remark") or ""
    now = tasks.now().replace(tzinfo=None, microsecond=0)
    with writes.tx() as cur:
        t = S._load(cur, tid)
        if not t or S.derive_stage(t) != "ISSUE":
            raise writes.WriteError("Not saved: this requisition is not pending issue any more.")
        issued, total = S._qty(t.get("issue_qty")), S._qty(t.get("quantity"))
        if qty < 0 or issued + qty > total:
            raise writes.WriteError(f"Not saved: issue qty must be between 0 and {total - issued}.")
        if qty == 0 and not (complete and issued > 0):
            raise writes.WriteError("Not saved: enter the qty issued.")
        new_issued = issued + qty
        hist = S._history(t.get("step2_timestamp"), qty, now) if qty else t.get("step2_timestamp")
        done = new_issued >= total or complete
        if done:
            if not qty:
                hist = S._history(t.get("step2_timestamp"), 0, now)
            cur.execute(f"""UPDATE {T} SET issue_qty=%s, step2_remarks=%s, step2_timestamp=%s, current_stage='RECEIVE',
                            status='Issued' WHERE task_id=%s""",
                        (new_issued, remark or t.get("step2_remarks"), hist, tid))
            _log(cur, tid, "ISSUE", "RECEIVE", remark, actor, now)
        else:
            cur.execute(f"UPDATE {T} SET issue_qty=%s, step2_remarks=%s, step2_timestamp=%s WHERE task_id=%s",
                        (new_issued, remark or t.get("step2_remarks"), hist, tid))
        _store_photo(cur, (t.get("materials_name") or "").strip(), data, kind, actor, tid, "ISSUE", now)
    return f"#{tid}: {qty} issued" + (" - pending receive." if done else f" ({total - new_issued} still to issue).")


def prepare_receive(scope, phone, tid, qty, remark=""):
    code = _approver_code(scope)
    if not code:
        raise tasks.ScopeError("Only Gourab Chakraborty / Sonu Kumar Yadav can receive.")
    r = _one(scope, tid, "RECEIVE")
    issued, old = S._qty(r.get("issue_qty")), S._qty(r.get("step4_RECEIVED_QTY"))
    try:
        rec = max(0, int(float(qty or 0)))
    except (TypeError, ValueError):
        rec = 0
    if rec <= 0 or old + rec > issued:
        raise tasks.ScopeError(f"Received qty must be between 1 and {issued - old}.")
    _need_photo(phone)
    summary = (f"Receive scaffolding {_what(r)}\n• Received now: {rec} (back so far {old} of {issued} issued)\n"
               "• Goes into Merge Stock for sorting\n• Photo: the one you just sent"
               + (f"\n• Remark: {remark.strip()[:500]}" if remark.strip() else ""))
    return features.propose(phone, NAME, "receive", {"id": int(tid), "qty": rec, "remark": remark.strip()[:500]},
                            summary, code)


def _exec_receive(p, actor, phone):
    """scaffolding_stages.py:648-683 receive()."""
    import writes
    if actor not in S.SCAFF_APPROVERS:
        raise writes.WriteError("Only Gourab Chakraborty / Sonu Kumar Yadav can receive.")
    data, kind = _photo(phone)
    tid, rec, remark = int(p["id"]), int(p["qty"]), p.get("remark") or ""
    now = tasks.now().replace(tzinfo=None, microsecond=0)
    with writes.tx() as cur:
        t = S._load(cur, tid)
        if not t or S.derive_stage(t) != "RECEIVE":
            raise writes.WriteError("Not saved: this requisition is not pending receive any more.")
        issued, old = S._qty(t.get("issue_qty")), S._qty(t.get("step4_RECEIVED_QTY"))
        if rec <= 0 or old + rec > issued:
            raise writes.WriteError(f"Not saved: received qty must be between 1 and {issued - old}.")
        legacy = (t.get("current_stage") or "").strip().upper() not in S.NEW_STAGES
        merge = (0 if legacy else S._qty(t.get("merge_stock"))) + rec
        cur.execute(f"""UPDATE {T} SET step4_RECEIVED_QTY=%s, step4_RECEIVED_DATE=%s, step4_remarks=%s, merge_stock=%s
                        WHERE task_id=%s""",
                    (old + rec, S._history(t.get("step4_RECEIVED_DATE"), rec, now), remark or t.get("step4_remarks"),
                     merge, tid))
        row = dict(t, step4_RECEIVED_QTY=old + rec, merge_stock=merge)
        if legacy:
            row.update(repair_required=0, painting_required=0, merge_status=0)
        st = S.flow_stage(row)                      # scaffolding_stages.py:640 _set_flow
        cur.execute(f"UPDATE {T} SET current_stage=%s, status=%s WHERE task_id=%s",
                    (st, {"RECEIVE": "Part received", "MERGE": "In merge stock",
                          "GOOD": "Awaiting Good Stock approval", "DONE": "Completed"}[st], tid))
        _store_photo(cur, (t.get("materials_name") or "").strip(), data, kind, actor, tid, "RECEIVE", now)
        _log(cur, tid, "RECEIVE", st, f"received {rec} into merge stock {remark}".strip(), actor, now)
    return f"#{tid}: {rec} received into Merge Stock."


# ── plug-in ─────────────────────────────────────────────────────────────────
_ID = {"type": "integer", "description": "scaffolding requisition id (#)"}
TOOLS = [
    {"name": "scaffolding_list", "who": "all",
     "description": "Scaffolding requisitions with stage (approval / issue / receive / merge / good / done / "
                    "rejected), quantities, deadline and counts per stage. mine=true for the asker's own; a stage "
                    "for e.g. pending approvals; task_id for one requisition.",
     "input_schema": {"type": "object", "properties": {
         "mine": {"type": "boolean"}, "task_id": {"type": "integer"},
         "stage": {"type": "string", "enum": ["APPROVAL", "ISSUE", "RECEIVE", "MERGE", "GOOD", "DONE", "REJECTED"]}},
         "additionalProperties": False}},
    {"name": "scaffolding_stock", "who": "all",
     "description": "Scaffolding stock per material (counted, issued, on site, merge / repair / painting / scrap, "
                    "good, available) and what is still out on site by location.",
     "input_schema": {"type": "object", "properties": {"material": {"type": "string"}},
                      "additionalProperties": False}},
    {"name": "scaffolding_options", "who": _can_raise,
     "description": "The New Scaffolding form's choices (issue to, department, location, materials, units, HODs). "
                    "Call before prepare_scaffolding_requisition when the asker has not given exact values.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "prepare_scaffolding_requisition", "who": _can_raise,
     "description": "Raise a scaffolding requisition (one or more materials). The asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "issue_to": {"type": "string"}, "department": {"type": "string"},
         "hod": {"type": "string", "description": "HOD name or employee code"},
         "location_of_use": {"type": "string"},
         "return_date": {"type": "string", "description": "date of return of materials, YYYY-MM-DD"},
         "items": {"type": "array", "items": {"type": "object", "properties": {
             "material": {"type": "string"}, "qty": {"type": "integer"}, "unit": {"type": "string"}},
             "required": ["material", "qty", "unit"]}}},
         "required": ["issue_to", "department", "hod", "location_of_use", "return_date", "items"],
         "additionalProperties": False}},
    {"name": "prepare_scaffolding_approval", "who": _is_approver,
     "description": "Approvers: approve or reject a requisition pending approval. The asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "task_id": _ID, "decision": {"type": "string", "enum": ["approve", "reject"]},
         "remark": {"type": "string"}}, "required": ["task_id", "decision"], "additionalProperties": False}},
    {"name": "prepare_scaffolding_issue", "who": _is_approver,
     "description": "Approvers: issue scaffolding (part qty, or complete=true to close the issue). Needs a photo "
                    "sent on WhatsApp first. The asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "task_id": _ID, "qty": {"type": "integer"}, "complete": {"type": "boolean"}, "remark": {"type": "string"}},
         "required": ["task_id"], "additionalProperties": False}},
    {"name": "prepare_scaffolding_receive", "who": _is_approver,
     "description": "Approvers: receive scaffolding back into Merge Stock. Needs a photo sent on WhatsApp first. "
                    "The asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "task_id": _ID, "qty": {"type": "integer"}, "remark": {"type": "string"}},
         "required": ["task_id", "qty"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "scaffolding_list":
        return list_requisitions(scope, bool(args.get("mine")), args.get("stage", ""), args.get("task_id"))
    if name == "scaffolding_stock":
        return stock(scope, args.get("material", ""))
    if name == "scaffolding_options":
        o = _options()
        return {**{k: v for k, v in o.items() if k != "hod"}, "hod": sorted(o["hod"].values())}
    if name == "prepare_scaffolding_requisition":
        return prepare_requisition(scope, phone, args)
    if name == "prepare_scaffolding_approval":
        return prepare_approval(scope, phone, args.get("task_id"), args.get("decision"), args.get("remark", ""))
    if name == "prepare_scaffolding_issue":
        return prepare_issue(scope, phone, args.get("task_id"), args.get("qty", 0), bool(args.get("complete")),
                             args.get("remark", ""))
    if name == "prepare_scaffolding_receive":
        return prepare_receive(scope, phone, args.get("task_id"), args.get("qty"), args.get("remark", ""))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {"create": _exec_create, "approve": _exec_approve, "issue": _exec_issue, "receive": _exec_receive}
JOBS = []
