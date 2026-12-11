"""
Sangam site dashboards (New Intrasite V2/APP.py, schema alcove_sales,
project_id 16 = SB_PROJECT_ID_FILTER, APP.py:48357):

  4 WH Parking        /parking, /parking/data          APP.py:52321, 52381
  2 WH Parking        /two_wheeler, /two_wheeler/data  APP.py:52690, 52730
  Parking pending     /reports/parking_pending         APP.py:56751, 56811
  Guarding Charges    /guarding_charges_dashboard/*    APP.py:62821, 62848

Who may see them: the Guarding Charges dashboard and the Parking Allocation
Pending report check SB_MENU_ALLOWED_EMP_CODES (APP.py:48332, 62825, 56815);
the two parking pages only check sign-in but are reached only from Sales
Booking pages (Price Appreciation, Guarding Charges), so the same list is used
for all of them, plus the bot's full-access list (which already reads the
alcove_sales schema with its data tools).

Writes mirrored (simple, role-checked on the portal):
  * reserve / release a 4 WH spot for the campaign (APP.py:52518
    parking_reservation, SB_MENU_ALLOWED_EMP_CODES only);
  * Guarding Charges completion / maintenance start dates (APP.py:62883
    gc_dashboard_update, SB_MENU_ALLOWED_EMP_CODES only). The Address field is
    left to the portal (a customer's home address).
NOT mirrored: allocating a spot to a flat (/parking/update, /two_wheeler/update)
checks only sign-in and re-writes sales_booking_master (sb_sync_parking_no),
so it stays on the portal. The month-wise guarding charges come live from the
Construction ERP API (gc_guarding_charges_live), which the bot does not call.
Customer mobile numbers and addresses are never returned.
"""

import logging
import re
from datetime import datetime

import features
import tasks

log = logging.getLogger("features.site_dashboards")

NAME = "site_dashboards"
PROMPT = ("- Sangam parking / guarding (Sales Booking users): parking_summary, parking_search, "
          "parking_pending_allocation, guarding_lookup; prepare_parking_reservation and prepare_guarding_dates "
          "change data after YES. Allocating a spot to a flat is done on the portal.")

DB = "alcove_sales"
PID = 16                                                     # APP.py:48357
SB_MENU_ALLOWED_EMP_CODES = {"AR002252", "AR000623", "AR002027", "AR002072", "AR000973",
                             "AR000471", "AR000220"}         # APP.py:48332
PK_CAMPAIGN_PURPOSE = "Campaigning - Fresh site visit"       # APP.py:52217
PK_TYPE_ORDER = ["Exclusive", "Regular", "Dependent", "Handicapped",
                 "Visitor", "EV charging stations", "Car Wash Area"]   # APP.py:52192
TW_TOWER4_ONLY_SPOTS_NOTE = "Some two-wheeler spots are for Tower 4 buyers only; P2. B-506 is blocked (APP.py:52653-52667)."


def _mine(scope):
    return {scope.me["emp_code"], *scope.me.get("aliases", [])}


def can_view(scope):
    return bool(scope.all_access or _mine(scope) & SB_MENU_ALLOWED_EMP_CODES)


def can_edit(scope):
    """Writes: exactly the portal's list (no bot full-access override)."""
    return bool(_mine(scope) & SB_MENU_ALLOWED_EMP_CODES)


def _editor_code(scope):
    return next((c for c in sorted(_mine(scope)) if c in SB_MENU_ALLOWED_EMP_CODES), None)


def _safe(s, n=40):
    """Literal-safe text for spot / flat / name search (run_query has no binding)."""
    return re.sub(r"[^A-Za-z0-9 .\-/]", "", str(s or "")).strip()[:n]


def _kind(kind):
    k = (kind or "four_wheeler").strip().lower().replace("-", "_").replace(" ", "_")
    if k in ("4", "4w", "4wh", "four", "four_wheeler", "car"):
        return "four_wheeler"
    if k in ("2", "2w", "2wh", "two", "two_wheeler", "bike"):
        return "two_wheeler"
    raise tasks.ScopeError("Which parking: four_wheeler or two_wheeler?")


def _tower(t):
    if t in (None, ""):
        return None
    try:
        return int(float(str(t).strip().upper().lstrip("T")))
    except ValueError:
        raise tasks.ScopeError("Tower: give the tower number (1-16).")


def _n(v):
    try:
        f = float(v)
        return int(f) if f == int(f) else f
    except (TypeError, ValueError):
        return v


def _clean(r):
    return {k: (_n(v) if isinstance(v, str) and re.fullmatch(r"-?\d+(\.\d+)?", v) else v)
            for k, v in r.items() if v not in (None, "")}


# ── reads ───────────────────────────────────────────────────────────────────
def parking_summary(scope, kind="four_wheeler", tower=None):
    """APP.py:52321 parking_dashboard / 52690 two_wheeler_dashboard KPIs + stock views."""
    k, tw = _kind(kind), _tower(tower)
    if k == "four_wheeler":
        t_sql = f" AND tower = {tw}" if tw is not None else ""
        kpi = tasks._q(f"SELECT COUNT(*) AS total, SUM(allocated) AS allocated FROM {DB}.parking_register "
                       f"WHERE project_id = {PID}{t_sql}", database=DB, limit=1)[0]
        res = tasks._q(f"SELECT COUNT(*) AS n FROM {DB}.parking_reservation r JOIN {DB}.parking_register p "
                       f"ON p.project_id = r.project_id AND p.parking_no = r.parking_no "
                       f"WHERE r.project_id = {PID}{t_sql.replace('tower', 'p.tower')}", database=DB, limit=1)
        by_type = tasks._q(f"SELECT type, COUNT(*) AS total, SUM(allocated) AS allocated FROM {DB}.parking_register "
                           f"WHERE project_id = {PID} AND type IS NOT NULL{t_sql} GROUP BY type", database=DB, limit=50)
        order = {t: i for i, t in enumerate(PK_TYPE_ORDER)}
        by_type.sort(key=lambda r: order.get(r.get("type"), 99))
        stock = tasks._q(f"SELECT * FROM {DB}.v_parking_stock" + (f" WHERE tower = {tw}" if tw is not None else ""),
                         database=DB, limit=200)
        total, alloc = _n(kpi.get("total")) or 0, _n(kpi.get("allocated")) or 0
        return {"kind": "4 WH parking (Sangam)", "tower": tw, "total": total, "allocated": alloc,
                "unallocated": total - alloc, "reserved_for_campaign": _n(res[0]["n"]) if res else None,
                "by_type": [_clean(r) for r in by_type], "stock_by_tower_level": [_clean(r) for r in stock]}
    t_sql = f" AND tower = {tw}" if tw is not None else ""
    kpi = tasks._q(f"SELECT COUNT(*) AS total, SUM(allocated) AS allocated FROM {DB}.two_wheeler_register "
                   f"WHERE project_id = {PID}{t_sql}", database=DB, limit=1)[0]
    stock = tasks._q(f"SELECT * FROM {DB}.v_two_wheeler_stock" + (f" WHERE tower = {tw}" if tw is not None else ""),
                     database=DB, limit=200)
    total, alloc = _n(kpi.get("total")) or 0, _n(kpi.get("allocated")) or 0
    return {"kind": "2 WH parking (Sangam)", "tower": tw, "total": total, "allocated": alloc,
            "unallocated": total - alloc, "stock_by_tower_floor": [_clean(r) for r in stock],
            "note": TW_TOWER4_ONLY_SPOTS_NOTE}


def parking_search(scope, kind="four_wheeler", query="", tower=None, floor="", status="", ptype=""):
    """APP.py:52293 pk_build_filters / 52700 tw_build_filters + the /data grid."""
    k, tw = _kind(kind), _tower(tower)
    table = "parking_register" if k == "four_wheeler" else "two_wheeler_register"
    where = [f"p.project_id = {PID}"]
    q = _safe(query)
    if query and len(q) < 2:
        raise tasks.ScopeError("Give at least two characters of the spot no., flat id or customer name.")
    if q:
        cols = ["parking_no", "flat_id", "customer_name"] + (["dependable_to"] if k == "four_wheeler" else [])
        where.append("(" + " OR ".join(f"p.{c} LIKE '%{q}%'" for c in cols) + ")")
    if tw is not None:
        where.append(f"p.tower = {tw}")
    if floor:
        where.append(f"p.floor = '{_safe(floor, 20)}'")
    st = (status or "").strip().lower()
    if st == "allocated":
        where.append("p.allocated = 1")
    elif st == "unallocated":
        where.append("p.allocated = 0")
    elif st == "reserved":
        if k != "four_wheeler":
            raise tasks.ScopeError("Only 4 WH spots can be reserved.")
        where.append(f"r.parking_no IS NOT NULL")
    if ptype and k == "four_wheeler":
        where.append(f"p.type = '{_safe(ptype, 30)}'")
    if k == "four_wheeler":
        sel = ("p.parking_no, p.type, p.dependable_to, p.flat_id, p.customer_name, p.tower, p.floor, p.level, "
               "p.allocated, p.conveyance_note, r.purpose AS reserved_for")
        frm = (f"{DB}.{table} p LEFT JOIN {DB}.parking_reservation r "
               f"ON r.project_id = p.project_id AND r.parking_no = p.parking_no")
    else:
        sel, frm = "p.parking_no, p.flat_id, p.customer_name, p.tower, p.floor, p.allocated", f"{DB}.{table} p"
    w = " AND ".join(where)
    total = tasks._q(f"SELECT COUNT(*) AS n FROM {frm} WHERE {w}", database=DB, limit=1)
    rows = tasks._q(f"SELECT {sel} FROM {frm} WHERE {w} ORDER BY p.parking_no", database=DB, limit=50)
    out = []
    for r in rows:
        x = _clean(r)
        x["allocated"] = "Allocated" if str(r.get("allocated")) in ("1", "True") else "Unallocated"
        out.append(x)
    n = _n(total[0]["n"]) if total else len(out)
    return {"kind": k, "matches": n, "spots": out, "not_listed": max(0, (n or 0) - len(out))}


def parking_pending(scope, kind="", tower=None):
    """APP.py:56751 rpt_parking_pending_rows: active bookings with purchased > allocated."""
    tw = _tower(tower)
    t_sql = f" AND CAST(m.bldg AS UNSIGNED) = {tw}" if tw is not None else ""
    out = {}
    if (kind or "") in ("", "four_wheeler", "4w", "car"):
        rows = tasks._q(
            f"SELECT m.booking_no, m.flat_id, m.customer_name, IFNULL(m.ground_level,0) AS gr_purchased, "
            f"IFNULL(m.level_1st_2nd,0) AS pod_purchased, IFNULL(m.ground_level,0)+IFNULL(m.level_1st_2nd,0) AS purchased, "
            f"IFNULL(alloc.n,0) AS allocated FROM {DB}.sales_booking_master m "
            f"LEFT JOIN (SELECT flat_id, COUNT(*) AS n FROM {DB}.parking_register WHERE project_id = {PID} "
            f"AND allocated = 1 GROUP BY flat_id) alloc ON alloc.flat_id = m.flat_id "
            f"WHERE m.project_id = {PID} AND m.cancelled_at IS NULL{t_sql} "
            f"AND (IFNULL(m.ground_level,0)+IFNULL(m.level_1st_2nd,0)) > IFNULL(alloc.n,0) ORDER BY m.flat_id",
            database=DB, limit=400)
        out["four_wheeler"] = _gap(rows)
    if (kind or "") in ("", "two_wheeler", "2w", "bike"):
        rows = tasks._q(
            f"SELECT m.booking_no, m.flat_id, m.customer_name, IFNULL(m.two_wheeler_parking,0) AS purchased, "
            f"IFNULL(alloc.n,0) AS allocated FROM {DB}.sales_booking_master m "
            f"LEFT JOIN (SELECT flat_id, COUNT(*) AS n FROM {DB}.two_wheeler_register WHERE project_id = {PID} "
            f"AND allocated = 1 GROUP BY flat_id) alloc ON alloc.flat_id = m.flat_id "
            f"WHERE m.project_id = {PID} AND m.cancelled_at IS NULL{t_sql} "
            f"AND IFNULL(m.two_wheeler_parking,0) > IFNULL(alloc.n,0) ORDER BY m.flat_id",
            database=DB, limit=400)
        out["two_wheeler"] = _gap(rows)
    if not out:
        raise tasks.ScopeError("Which parking: four_wheeler or two_wheeler (or leave it empty for both)?")
    return {"tower": tw, **out, "note": "4 WH purchased vs allocated is compared across both levels together "
                                        "(as the portal report does)."}


def _gap(rows):
    items = []
    for r in rows:
        x = _clean(r)
        x["gap"] = (_n(r.get("purchased")) or 0) - (_n(r.get("allocated")) or 0)
        items.append(x)
    return {"flats": len(items), "spots_pending": sum(x["gap"] for x in items), "list": items[:60],
            "not_listed": max(0, len(items) - 60)}


def guarding_lookup(scope, query="", tower=None, floor=""):
    """APP.py:62786-62819 gc_dashboard_filters / gc_dashboard_query (no mobile, address)."""
    where = [f"m.project_id = {PID}", "m.cancelled_at IS NULL"]
    q = _safe(query)
    if query and len(q) < 2:
        raise tasks.ScopeError("Give at least two characters of the flat id or customer name.")
    if q:
        where.append(f"(m.flat_id LIKE '%{q}%' OR m.customer_name LIKE '%{q}%')")
    tw = _tower(tower)
    if tw is not None:
        where.append(f"CAST(m.bldg AS UNSIGNED) = {tw}")
    if floor:
        where.append(f"m.floor = '{_safe(floor, 10)}'")
    w = " AND ".join(where)
    total = tasks._q(f"SELECT COUNT(*) AS n FROM {DB}.sales_booking_master m WHERE {w}", database=DB, limit=1)
    rows = tasks._q(
        f"SELECT m.booking_no, m.flat_id, m.booking_date, "
        f"COALESCE(m.deed_conveyance_registration_date, m.conveyance_date) AS deed_of_conveyance_date, "
        f"m.customer_name, m.bldg AS tower, m.unitno, m.floor, m.superbuilt AS sba, "
        f"m.four_wheeler_parking_no AS parking, g.completion_date, g.maintenance_start_date "
        f"FROM {DB}.sales_booking_master m LEFT JOIN {DB}.guarding_charges_extra g "
        f"ON g.project_id = m.project_id AND g.booking_no = m.booking_no WHERE {w} ORDER BY m.flat_id",
        database=DB, limit=30)
    n = _n(total[0]["n"]) if total else len(rows)
    return {"bookings": n, "rows": [_clean(r) for r in rows], "not_listed": max(0, (n or 0) - len(rows)),
            "note": "Month-wise guarding charges come live from the Construction ERP on the portal's Guarding "
                    "Charges Dashboard; they are not read here."}


# ── writes ──────────────────────────────────────────────────────────────────
def prepare_reservation(scope, phone, parking_no, action):
    code = _editor_code(scope)
    if not code:
        raise tasks.ScopeError("Only Sales Booking users can reserve or release campaign parking.")
    pno = _safe(parking_no, 20)
    if not pno or action not in ("reserve", "release"):
        raise tasks.ScopeError("Give the 4 WH spot no. (e.g. Gr. C-676) and reserve or release.")
    spot = tasks._q(f"SELECT p.parking_no, p.allocated, p.flat_id, p.tower, p.type, r.purpose FROM {DB}.parking_register p "
                    f"LEFT JOIN {DB}.parking_reservation r ON r.project_id = p.project_id AND r.parking_no = p.parking_no "
                    f"WHERE p.project_id = {PID} AND p.parking_no = '{pno}'", database=DB, limit=1)
    if not spot:
        raise tasks.ScopeError(f"Parking spot {pno} not found.")
    s = spot[0]
    if action == "reserve":
        if str(s.get("allocated")) in ("1", "True") or s.get("flat_id"):
            raise tasks.ScopeError(f"{pno} is allocated to {s.get('flat_id') or 'a flat'}; only an unallocated "
                                   "spot can be reserved.")
        if s.get("purpose"):
            raise tasks.ScopeError(f"{pno} is already reserved for {s['purpose']}.")
        summary = f"Reserve 4 WH spot {pno} (Tower {s.get('tower')}, {s.get('type')}) for '{PK_CAMPAIGN_PURPOSE}'."
    else:
        if not s.get("purpose"):
            raise tasks.ScopeError(f"{pno} is not reserved.")
        summary = f"Release 4 WH spot {pno} from '{s['purpose']}' so it can be allocated again."
    return features.propose(phone, NAME, "reservation", {"parking_no": s["parking_no"], "action": action},
                            summary, code)


def _exec_reservation(p, actor, phone):
    """APP.py:52518-52566 parking_reservation."""
    import writes
    if actor not in SB_MENU_ALLOWED_EMP_CODES:
        raise writes.WriteError("Only Sales Booking users can reserve or release campaign parking.")
    pno, action = p["parking_no"], p["action"]
    if action not in ("reserve", "release"):
        raise writes.WriteError("Not saved: unknown action.")
    with writes.tx() as cur:
        cur.execute(f"SELECT `allocated`, `flat_id` FROM `{DB}`.`parking_register` "
                    "WHERE `project_id`=%s AND `parking_no`=%s FOR UPDATE", (PID, pno))
        spot = cur.fetchone()
        if not spot:
            raise writes.WriteError("Not saved: parking spot not found.")
        if action == "reserve":
            if spot.get("allocated") in (1, "1", True) or spot.get("flat_id"):
                raise writes.WriteError(f"Not saved: {pno} is allocated to {spot.get('flat_id') or 'a flat'}; "
                                        "only an unallocated spot can be reserved.")
            cur.execute(f"INSERT IGNORE INTO `{DB}`.`parking_reservation` "
                        "(`project_id`, `parking_no`, `purpose`, `reserved_by`) VALUES (%s, %s, %s, %s)",
                        (PID, pno, PK_CAMPAIGN_PURPOSE, actor))
        else:
            cur.execute(f"DELETE FROM `{DB}`.`parking_reservation` WHERE `project_id`=%s AND `parking_no`=%s",
                        (PID, pno))
    log.info("parking campaign_%s %s by %s", action, pno, actor)   # the portal's log_event('parking', ...)
    return f"{pno} {'reserved for ' + PK_CAMPAIGN_PURPOSE if action == 'reserve' else 'released'}."


def _d(s, what):
    s = (s or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise tasks.ScopeError(f"{what}: give it as YYYY-MM-DD.")


def prepare_guarding_dates(scope, phone, flat_or_booking, completion_date="", maintenance_start_date=""):
    code = _editor_code(scope)
    if not code:
        raise tasks.ScopeError("Only Sales Booking users can edit the Guarding Charges Dashboard.")
    fields = {k: v for k, v in (("completion_date", _d(completion_date, "Completion date")),
                                ("maintenance_start_date", _d(maintenance_start_date, "Maintenance start date")))
              if v}
    if not fields:
        raise tasks.ScopeError("Give the completion date and/or the maintenance start date (YYYY-MM-DD).")
    ref = str(flat_or_booking or "").strip()
    cond = f"m.booking_no = {int(ref)}" if ref.isdigit() else f"m.flat_id = '{_safe(ref, 20)}'"
    rows = tasks._q(f"SELECT m.booking_no, m.flat_id, g.completion_date, g.maintenance_start_date "
                    f"FROM {DB}.sales_booking_master m LEFT JOIN {DB}.guarding_charges_extra g "
                    f"ON g.project_id = m.project_id AND g.booking_no = m.booking_no "
                    f"WHERE m.project_id = {PID} AND m.cancelled_at IS NULL AND {cond}", database=DB, limit=3)
    if len(rows) != 1:
        raise tasks.ScopeError(f"No single active Sangam booking matches '{ref}': give the flat id (e.g. T4 12B) "
                               "or the booking no.")
    r = rows[0]
    lines = [f"• {k.replace('_', ' ').capitalize()}: {r.get(k) or '-'} -> {v}" for k, v in fields.items()]
    summary = f"Guarding Charges, flat {r['flat_id']} (booking {r['booking_no']})\n" + "\n".join(lines)
    return features.propose(phone, NAME, "guarding_dates", {"booking_no": int(r["booking_no"]), **fields},
                            summary, code)


def _exec_guarding_dates(p, actor, phone):
    """APP.py:62883-62920 gc_dashboard_update (only the two date columns)."""
    import writes
    if actor not in SB_MENU_ALLOWED_EMP_CODES:
        raise writes.WriteError("Only Sales Booking users can edit the Guarding Charges Dashboard.")
    cols = [c for c in ("completion_date", "maintenance_start_date") if p.get(c)]
    if not cols:
        raise writes.WriteError("Not saved: no date given.")
    with writes.tx() as cur:
        cur.execute(f"SELECT `booking_no` FROM `{DB}`.`sales_booking_master` WHERE `project_id`=%s "
                    "AND `booking_no`=%s AND `cancelled_at` IS NULL", (PID, int(p["booking_no"])))
        if not cur.fetchone():
            raise writes.WriteError("Not saved: that booking is no longer active.")
        cur.execute(
            f"INSERT INTO `{DB}`.`guarding_charges_extra` (`project_id`, `booking_no`, "
            + ", ".join(f"`{c}`" for c in cols) + ", `updated_by`) VALUES (%s, %s, "
            + ", ".join(["%s"] * len(cols)) + ", %s) ON DUPLICATE KEY UPDATE "
            + ", ".join(f"`{c}`=VALUES(`{c}`)" for c in cols) + ", `updated_by`=VALUES(`updated_by`)",
            [PID, int(p["booking_no"])] + [p[c] for c in cols] + [actor])
    return f"Guarding Charges dates saved for booking {p['booking_no']}."


# ── plug-in ─────────────────────────────────────────────────────────────────
_KIND = {"type": "string", "enum": ["four_wheeler", "two_wheeler"]}
TOOLS = [
    {"name": "parking_summary", "who": can_view,
     "description": "Sangam 4 WH or 2 WH parking counts: total / allocated / unallocated (/ reserved), by type, "
                    "and stock per tower and level / floor. Optional tower.",
     "input_schema": {"type": "object", "properties": {"kind": _KIND, "tower": {"type": "integer"}},
                      "additionalProperties": False}},
    {"name": "parking_search", "who": can_view,
     "description": "Find Sangam parking spots by spot no., flat id or customer name, or list spots by tower, "
                    "floor, status (allocated / unallocated / reserved) and 4 WH type.",
     "input_schema": {"type": "object", "properties": {
         "kind": _KIND, "query": {"type": "string"}, "tower": {"type": "integer"}, "floor": {"type": "string"},
         "status": {"type": "string", "enum": ["allocated", "unallocated", "reserved", "all"]},
         "type": {"type": "string"}}, "additionalProperties": False}},
    {"name": "parking_pending_allocation", "who": can_view,
     "description": "Sangam flats whose purchased parking is not yet allocated (4 WH and / or 2 WH), optional tower.",
     "input_schema": {"type": "object", "properties": {"kind": _KIND, "tower": {"type": "integer"}},
                      "additionalProperties": False}},
    {"name": "guarding_lookup", "who": can_view,
     "description": "Guarding Charges Dashboard rows for Sangam bookings: flat, booking / conveyance dates, tower, "
                    "floor, SBA, parking, completion and maintenance start dates. Search by flat id or customer name.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string"}, "tower": {"type": "integer"}, "floor": {"type": "string"}},
         "additionalProperties": False}},
    {"name": "prepare_parking_reservation", "who": can_edit,
     "description": "Sales Booking users: reserve an unallocated 4 WH spot for the campaign, or release it. "
                    "The asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "parking_no": {"type": "string"}, "action": {"type": "string", "enum": ["reserve", "release"]}},
         "required": ["parking_no", "action"], "additionalProperties": False}},
    {"name": "prepare_guarding_dates", "who": can_edit,
     "description": "Sales Booking users: set a booking's completion date and / or maintenance start date on the "
                    "Guarding Charges Dashboard. The asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "flat": {"type": "string", "description": "flat id (e.g. T4 12B) or booking no."},
         "completion_date": {"type": "string"}, "maintenance_start_date": {"type": "string"}},
         "required": ["flat"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "parking_summary":
        return parking_summary(scope, args.get("kind"), args.get("tower"))
    if name == "parking_search":
        st = args.get("status", "")
        return parking_search(scope, args.get("kind"), args.get("query", ""), args.get("tower"),
                              args.get("floor", ""), "" if st == "all" else st, args.get("type", ""))
    if name == "parking_pending_allocation":
        return parking_pending(scope, args.get("kind", ""), args.get("tower"))
    if name == "guarding_lookup":
        return guarding_lookup(scope, args.get("query", ""), args.get("tower"), args.get("floor", ""))
    if name == "prepare_parking_reservation":
        return prepare_reservation(scope, phone, args.get("parking_no"), args.get("action"))
    if name == "prepare_guarding_dates":
        return prepare_guarding_dates(scope, phone, args.get("flat"), args.get("completion_date", ""),
                                      args.get("maintenance_start_date", ""))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {"reservation": _exec_reservation, "guarding_dates": _exec_guarding_dates}
JOBS = []
