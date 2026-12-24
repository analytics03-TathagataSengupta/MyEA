"""
Unit Hold: the Sales Booking Suite's "Unit on Hold" tab (Sangam) and the
standalone /unit_hold_triveni dashboard, mirrored from New Intrasite V2/APP.py.

Portal (APP.py):
  * Tables (alcove_sales): `unit_hold` (Sangam, SBS_HOLD_TABLE, :52915) and
    `unit_hold_triveni` (SBS_HOLD_TABLE_TRIVENI, :62974). Columns: the
    SBS_HOLD_COLUMNS list (:53050) + is_active, created_by/at, updated_by/at,
    released_by/at (DDL :62978). No log/history table: a released row stays
    with is_active=0 ("soft release, the row stays as history", :54247).
  * Who:
      Sangam view   SB_VIEW_ALLOWED_EMP_CODES  (/unit_hold/data :54132)
      Sangam write  SB_MENU_ALLOWED_EMP_CODES  (create :54180, update :54217,
                                                release :54250)
      Triveni view + write  SB_MENU_ALLOWED_EMP_CODES (:63029 :63055 :63084
                                                       :63121 :63154)
    Lists copied from APP.py:48332-48345.
  * Create (:54177 / :63081): flat id required; refused when the flat already
    has an active hold ("... is already on hold. Release the existing hold
    first."); INSERT the hold columns + created_by. No duration limit, no
    sold check, no notification in the portal.
  * Update (:54214 / :63118): SET <hold columns>, updated_by, updated_at=NOW().
    "Extend" here = set rehold_date (the portal's "Rehold Date" column).
  * Release (:54246 / :63151): SET is_active=0, released_by, released_at=NOW()
    WHERE id AND is_active=1.
  * Status values: SBS_HOLD_STATUSES (:53907).

Bot-side additions (stricter than the portal, never looser): a Sangam flat
must exist in raw_sheet (project 16) to be held; a Sold / Not Open for Sale
flat is flagged in the summary; extend only touches an ACTIVE hold.

The portal has no hold expiry. The reminder job (off unless UNIT_HOLD_REMINDER=1)
treats a hold as due UNIT_HOLD_DAYS (default 7) after its rehold date, else
its hold date, and reminds the creator UNIT_HOLD_REMIND_HOURS (default 24)
before that.
"""

import logging
import os
import re
from datetime import date, datetime, timedelta

import features
import tasks

log = logging.getLogger("features.unit_hold")

NAME = "unit_hold"
PROMPT = ("- Unit Hold (Sangam / Triveni, sales booking team only): unit_hold_list shows holds; "
          "prepare_unit_hold_create / _release / _extend propose a change the asker must confirm.")

# APP.py:48332-48345 (keep in step with the portal)
SB_MENU_ALLOWED = {"AR002252", "AR000623", "AR002027", "AR002072", "AR000973", "AR000471", "AR000220"}
SB_VIEW_ONLY = {"AR001275", "AR000611", "AR000510", "AR002122", "AR001749", "AR000258", "AR000608",
                "AR002258", "AR002265"}
SB_VIEW_ALLOWED = SB_MENU_ALLOWED | SB_VIEW_ONLY

# APP.py:53907
HOLD_STATUSES = ["Unit on Hold-NK", "Unit on Hold-Others", "Booking On Hold",
                 "Unit Kept on Hold, Not to Offer"]

DB = "alcove_sales"
TABLES = {"sangam": "unit_hold", "triveni": "unit_hold_triveni"}
LABEL = {"sangam": "New Kolkata - Sangam", "triveni": "New Kolkata - Triveni"}

# SBS_HOLD_COLUMNS (APP.py:53050), shown as the portal grid shows them
SHOW_COLS = ["id", "flat_id", "tower", "date_of_hold", "rehold_date", "hold_by", "customer_name",
             "executive", "status", "total_price", "area", "remarks", "finance_by", "scheme",
             "created_by", "is_active", "released_by", "released_at"]

_SANGAM_FLAT = re.compile(r"^\s*T?\s*(\d{1,2})\s*[- ]?\s*(\d{1,2})\s*-?\s*([A-P])\s*$", re.I)
_FREE_FLAT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ./-]{0,39}$")
_TEXT_MAX = 255


# ── access ──────────────────────────────────────────────────────────────────
def _my_codes(scope):
    me = scope.me or {}
    return {str(c).upper() for c in [me.get("emp_code"), *(me.get("aliases") or [])] if c}


def can_view(scope):
    return bool(scope.all_access or _my_codes(scope) & SB_VIEW_ALLOWED)


def can_edit(scope):
    return bool(_my_codes(scope) & SB_MENU_ALLOWED)


def _can_view_project(scope, project):
    return bool(scope.all_access or (can_edit(scope) if project == "triveni" else can_view(scope)))


# ── tools ───────────────────────────────────────────────────────────────────
_PROJECT = {"type": "string", "enum": ["sangam", "triveni"],
            "description": "Project; default sangam."}
_FLAT = {"type": "string", "description": "Flat id, e.g. 'T5 8K' (Sangam) or the Triveni office no."}

TOOLS = [
    {"name": "unit_hold_list", "who": can_view,
     "description": "Units on hold (Sangam Booking Suite / Triveni Unit Hold). Use for 'which units are "
                    "on hold', 'my holds', 'is T5 8K on hold'. Active holds unless include_released.",
     "input_schema": {"type": "object", "properties": {
         "project": _PROJECT,
         "mine": {"type": "boolean", "description": "Only holds the asker created."},
         "flat": {"type": "string", "description": "Flat id / tower / text to search."},
         "status": {"type": "string", "enum": HOLD_STATUSES},
         "include_released": {"type": "boolean"}},
         "additionalProperties": False}},
    {"name": "prepare_unit_hold_create", "who": can_edit,
     "description": "Propose putting a unit on hold (the asker must reply YES). Needs flat and status.",
     "input_schema": {"type": "object", "properties": {
         "project": _PROJECT, "flat": _FLAT,
         "status": {"type": "string", "enum": HOLD_STATUSES},
         "hold_by": {"type": "string"}, "customer_name": {"type": "string"},
         "executive": {"type": "string"},
         "date_of_hold": {"type": "string", "description": "YYYY-MM-DD; default today."},
         "total_price": {"type": "number"}, "area": {"type": "number"},
         "finance_by": {"type": "string"}, "scheme": {"type": "string"},
         "remarks": {"type": "string"}},
         "required": ["flat", "status"], "additionalProperties": False}},
    {"name": "prepare_unit_hold_release", "who": can_edit,
     "description": "Propose releasing an active hold (by flat or hold id); the asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "project": _PROJECT, "flat": _FLAT, "hold_id": {"type": "integer"}},
         "additionalProperties": False}},
    {"name": "prepare_unit_hold_extend", "who": can_edit,
     "description": "Propose re-holding (extending) an active hold: sets its Rehold Date "
                    "(default today); the asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "project": _PROJECT, "flat": _FLAT, "hold_id": {"type": "integer"},
         "rehold_date": {"type": "string", "description": "YYYY-MM-DD; default today."},
         "remarks": {"type": "string"}},
         "additionalProperties": False}},
]


# ── helpers ─────────────────────────────────────────────────────────────────
def _project(args):
    p = str(args.get("project") or "sangam").strip().lower()
    if p not in TABLES:
        raise tasks.ScopeError("Project must be Sangam or Triveni.")
    return p


def _flat(project, raw):
    s = str(raw or "").strip()
    if project == "sangam":
        m = _SANGAM_FLAT.match(s)
        if not m:
            raise tasks.ScopeError(f"'{s}' is not a Sangam flat id (like 'T5 8K').")
        return f"T{int(m.group(1))} {int(m.group(2))}{m.group(3).upper()}"
    s = " ".join(s.split())
    if not _FREE_FLAT.match(s):
        raise tasks.ScopeError(f"'{s}' is not a valid unit / office number.")
    return s


def _lit(s):
    """A validated flat id as an SQL literal (only [A-Za-z0-9 ./-] reach here)."""
    if not _FREE_FLAT.match(s or ""):
        raise tasks.ScopeError("Invalid unit id.")
    return "'" + s + "'"


def _txt(v):
    s = " ".join(str(v).split()) if v is not None else ""
    return s[:_TEXT_MAX] or None


def _num(v):
    if v in (None, ""):
        return None
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        raise tasks.ScopeError(f"'{v}' is not a number.")


def _day(v, default_today=True):
    if v in (None, ""):
        return tasks.now().date().isoformat() if default_today else None
    try:
        return datetime.strptime(str(v).strip()[:10], "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise tasks.ScopeError(f"Give the date as YYYY-MM-DD, not '{v}'.")


def _clean(r):
    out = {}
    for k in SHOW_COLS:
        v = r.get(k)
        if v in (None, ""):
            continue
        if isinstance(v, (datetime, date)):
            v = v.isoformat(sep=" ") if isinstance(v, datetime) else v.isoformat()
        out[k] = v
    return out


def _unit_status(project, flat):
    """Sangam: raw_sheet (project 16) status; Triveni: raw_sheet_triveni by office no.
    None when the unit is not in the master list."""
    if project == "sangam":
        rows = tasks._q(f"SELECT status FROM {DB}.raw_sheet WHERE project_id = 16 "
                        f"AND flat_id = {_lit(flat)} LIMIT 1", database=DB, limit=1)
    else:
        digits = re.sub(r"\D", "", flat)
        if not digits:
            return None
        rows = tasks._q(f"SELECT status FROM {DB}.raw_sheet_triveni WHERE office_no = '{digits}' "
                        f"LIMIT 1", database=DB, limit=1)
    return (rows[0].get("status") or "").strip() if rows else None


def _find_hold(project, args):
    """The one ACTIVE hold named by hold_id or flat."""
    table = TABLES[project]
    if args.get("hold_id"):
        where = f"id = {int(args['hold_id'])}"
    elif args.get("flat"):
        where = f"flat_id = {_lit(_flat(project, args['flat']))}"
    else:
        raise tasks.ScopeError("Which unit? Give the flat id or the hold id.")
    rows = tasks._q(f"SELECT {', '.join(SHOW_COLS)} FROM {DB}.{table} WHERE {where} AND is_active = 1 "
                    f"ORDER BY id DESC LIMIT 3", database=DB, limit=3)
    if not rows:
        raise tasks.ScopeError("No active hold found for that unit in " + LABEL[project] + ".")
    return rows[0]


# ── run ─────────────────────────────────────────────────────────────────────
def run(scope, phone, name, args, state):
    project = _project(args)
    if name == "unit_hold_list":
        if not _can_view_project(scope, project):
            raise tasks.ScopeError("You don't have access to the Triveni Unit Hold page.")
        return _list(scope, project, args)
    if not can_edit(scope):
        raise tasks.ScopeError("Only the sales booking team can change unit holds.")
    actor = scope.me["emp_code"]
    if name == "prepare_unit_hold_create":
        return _prepare_create(phone, actor, project, args)
    if name == "prepare_unit_hold_release":
        h = _find_hold(project, args)
        summary = (f"Release the hold on *{h['flat_id']}* ({LABEL[project]})\n"
                   f"• Status: {h.get('status') or '-'}\n• Held since: {h.get('date_of_hold') or '-'}"
                   + (f"\n• Hold by: {h['hold_by']}" if h.get("hold_by") else ""))
        return features.propose(phone, NAME, "release",
                                {"project": project, "id": int(h["id"]), "flat_id": h["flat_id"]},
                                summary, actor)
    if name == "prepare_unit_hold_extend":
        h = _find_hold(project, args)
        rehold = _day(args.get("rehold_date"))
        remarks = _txt(args.get("remarks"))
        summary = (f"Re-hold *{h['flat_id']}* ({LABEL[project]})\n• Rehold date: {rehold}"
                   f"\n• Held since: {h.get('date_of_hold') or '-'}"
                   + (f"\n• Remarks: {remarks}" if remarks else ""))
        return features.propose(phone, NAME, "extend",
                                {"project": project, "id": int(h["id"]), "flat_id": h["flat_id"],
                                 "rehold_date": rehold, "remarks": remarks}, summary, actor)
    raise tasks.ScopeError("Unknown tool.")


def _list(scope, project, args):
    table = TABLES[project]
    where = [] if args.get("include_released") else ["is_active = 1"]
    if args.get("mine"):
        where.append(f"UPPER(created_by) IN ({tasks._in_list(_my_codes(scope))})")
    if args.get("status"):
        if args["status"] not in HOLD_STATUSES:
            raise tasks.ScopeError("Unknown hold status.")
        where.append("status = '" + args["status"].replace("'", "''") + "'")
    if args.get("flat"):
        term = re.sub(r"[^A-Za-z0-9 -]", "", str(args["flat"]))[:30].strip()
        try:
            term = _flat(project, term) if project == "sangam" else term
            where.append(f"flat_id = '{term}'")
        except tasks.ScopeError:
            if term:   # like the portal's search box (sbs_hold_filters, APP.py:53687)
                where.append(f"(flat_id LIKE '%{term}%' OR tower LIKE '%{term}%')")
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    rows = tasks._q(f"SELECT {', '.join(SHOW_COLS)} FROM {DB}.{table} {clause} "
                    f"ORDER BY date_of_hold DESC, id DESC LIMIT 200", database=DB, limit=200)
    by_status = {}
    for r in rows:
        if str(r.get("is_active")) == "1":
            by_status[r.get("status") or "-"] = by_status.get(r.get("status") or "-", 0) + 1
    return {"project": LABEL[project], "count": len(rows), "active_by_status": by_status,
            "holds": [_clean(r) for r in rows],
            "note": "Showing the latest 200." if len(rows) >= 200 else ""}


def _prepare_create(phone, actor, project, args):
    flat = _flat(project, args.get("flat"))
    status = args.get("status")
    if status not in HOLD_STATUSES:
        raise tasks.ScopeError("Status must be one of: " + ", ".join(HOLD_STATUSES) + ".")
    unit_status = _unit_status(project, flat)
    if project == "sangam" and unit_status is None:
        raise tasks.ScopeError(f"{flat} is not in the Sangam raw sheet. Check the flat id.")
    held = tasks._q(f"SELECT id FROM {DB}.{TABLES[project]} WHERE flat_id = {_lit(flat)} "
                    f"AND is_active = 1 LIMIT 1", database=DB, limit=1)
    if held:   # APP.py:54193 / :63097
        raise tasks.ScopeError(f"{flat} is already on hold. Release the existing hold first.")
    tower = _txt(args.get("tower"))
    if not tower and project == "sangam":
        tower = "TOWER " + flat.split()[0][1:]          # stored like that on the portal
    p = {"project": project, "flat_id": flat, "tower": tower, "status": status,
         "date_of_hold": _day(args.get("date_of_hold")),
         "hold_by": _txt(args.get("hold_by")), "customer_name": _txt(args.get("customer_name")),
         "executive": _txt(args.get("executive")), "total_price": _num(args.get("total_price")),
         "area": _num(args.get("area")), "finance_by": _txt(args.get("finance_by")),
         "scheme": _txt(args.get("scheme")), "remarks": _txt(args.get("remarks"))}
    lines = [f"Put *{flat}* on hold ({LABEL[project]})", f"• Status: {status}",
             f"• Date of hold: {p['date_of_hold']}"]
    labels = [("hold_by", "Hold by"), ("customer_name", "Customer"), ("executive", "Executive"),
              ("total_price", "Total price"), ("area", "Area"), ("finance_by", "Finance by"),
              ("scheme", "Scheme"), ("remarks", "Remarks")]
    lines += [f"• {lab}: {p[k]}" for k, lab in labels if p[k] not in (None, "")]
    if unit_status and unit_status.lower() != "unsold":
        lines.append(f"⚠ The raw sheet shows this unit as *{unit_status}*.")
    elif project == "triveni" and unit_status is None:
        lines.append("⚠ This office number is not in the Triveni raw sheet.")
    return features.propose(phone, NAME, "create", p, "\n".join(lines), actor)


# ── confirmed writes ────────────────────────────────────────────────────────
def _guard(actor, params):
    import writes
    if str(actor or "").upper() not in SB_MENU_ALLOWED:
        raise writes.WriteError("only the sales booking team can change unit holds.")
    project = params.get("project")
    if project not in TABLES:
        raise writes.WriteError("unknown project.")
    return f"{DB}.{TABLES[project]}"


_INSERT_COLS = ["flat_id", "tower", "date_of_hold", "hold_by", "customer_name", "executive", "status",
                "total_price", "area", "remarks", "finance_by", "scheme"]


def _do_create(params, actor, phone):
    """APP.py:54177 sbs_unit_hold_create / :63081 unit_hold_triveni_create."""
    import writes
    table = _guard(actor, params)
    with writes.tx() as cur:
        cur.execute(f"SELECT id FROM {table} WHERE flat_id = %s AND is_active = 1 FOR UPDATE",
                    (params["flat_id"],))
        if cur.fetchone():
            raise writes.WriteError(f"{params['flat_id']} is already on hold. Release the existing hold first.")
        cols = _INSERT_COLS + ["created_by"]
        cur.execute(f"INSERT INTO {table} ({', '.join('`%s`' % c for c in cols)}) "
                    f"VALUES ({', '.join(['%s'] * len(cols))})",
                    [params.get(c) for c in _INSERT_COLS] + [actor])
        new_id = cur.lastrowid
    return f"{params['flat_id']} is now on hold ({params['status']}), hold #{new_id}."


def _do_release(params, actor, phone):
    """APP.py:54246 sbs_unit_hold_release / :63151 unit_hold_triveni_release."""
    import writes
    table = _guard(actor, params)
    with writes.tx() as cur:
        n = cur.execute(f"UPDATE {table} SET `is_active`=0, `released_by`=%s, `released_at`=NOW() "
                        f"WHERE `id`=%s AND `is_active`=1", (actor, int(params["id"])))
    if not n:
        raise writes.WriteError("hold not found or already released.")
    return f"Hold on {params['flat_id']} released."


def _do_extend(params, actor, phone):
    """APP.py:54214 / :63118 (update): only rehold_date (+ remarks), on an active hold."""
    import writes
    table = _guard(actor, params)
    with writes.tx() as cur:
        n = cur.execute(f"UPDATE {table} SET `rehold_date`=%s, `remarks`=COALESCE(%s, `remarks`), "
                        f"`updated_by`=%s, `updated_at`=NOW() WHERE `id`=%s AND `is_active`=1",
                        (params["rehold_date"], params.get("remarks"), actor, int(params["id"])))
    if not n:
        raise writes.WriteError("hold not found or already released.")
    return f"{params['flat_id']} re-held from {params['rehold_date']}."


ACTIONS = {"create": _do_create, "release": _do_release, "extend": _do_extend}


# ── reminder job ────────────────────────────────────────────────────────────
def _env_int(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def reminder_on():
    return os.environ.get("UNIT_HOLD_REMINDER", "").strip() == "1"


def _as_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def due_holds(now):
    """Active holds whose reminder time has come and whose (assumed) expiry
    has not passed: [(project, row, expiry)]."""
    days, hours = _env_int("UNIT_HOLD_DAYS", 7), _env_int("UNIT_HOLD_REMIND_HOURS", 24)
    since = (now - timedelta(days=days + 1)).date().isoformat()
    out = []
    for project, table in TABLES.items():
        rows = tasks._q(f"SELECT id, flat_id, status, date_of_hold, rehold_date, created_by FROM {DB}.{table} "
                        f"WHERE is_active = 1 AND COALESCE(rehold_date, date_of_hold) >= '{since}' "
                        f"LIMIT 300", database=DB, limit=300)
        for r in rows:
            base = _as_date(r.get("rehold_date")) or _as_date(r.get("date_of_hold"))
            if not base:
                continue
            expiry = datetime.combine(base, datetime.min.time()) + timedelta(days=days)
            if expiry - timedelta(hours=hours) <= now < expiry:
                out.append((project, r, expiry))
    return out


def _remind(now):
    if not reminder_on():
        return 0
    import actions
    import store
    sent = 0
    for project, r, expiry in due_holds(now):
        base = _as_date(r.get("rehold_date")) or _as_date(r.get("date_of_hold"))
        k = f"uhrem.{project}.{r['id']}.{base}"
        if store.get(k):
            continue
        store.put(k, 1)
        code = str(r.get("created_by") or "").strip().upper()
        try:
            tasks._code(code)
        except ValueError:
            continue
        text = (f"*Unit hold reminder*\n{r['flat_id']} ({LABEL[project]}) has been on hold since {base} "
                f"({r.get('status') or 'on hold'}). It falls due on {expiry:%d %b %Y}: re-hold or release it.")
        if actions.notify(code, text, f"ea-uhrem-{project}-{r['id']}-{base}"):
            sent += 1
    return sent


JOBS = [features.Job(
    "unit_hold_reminder",
    # hourly in working hours, only when switched on
    when=lambda now: reminder_on() and now.minute == 0 and 9 <= now.hour <= 20,
    run=_remind,
    key=lambda now: now.strftime("%Y-%m-%d %H"))]
