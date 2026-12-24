"""
Sales reports and inventory (New Kolkata - Sangam), read-only.

Mirrors New Intrasite V2/APP.py (portal commit in vendor/SOURCE_COMMIT):

  ACCESS (copied lists, keep in step with APP.py:48332-48352)
    /reports/*            session emp_code in SB_REPORTS_ALLOWED_EMP_CODES
                          (= SB_MENU_ALLOWED | SB_REPORTS_ONLY), e.g. APP.py:56375,
                          56389, 56933, 57163, 57857, 58271, 58536, 58843, 61840
    /reports/parking_pending   SB_MENU_ALLOWED_EMP_CODES only (APP.py:56815)
    /raw_sheet, /raw_sheet/data  SB_VIEW_ALLOWED_EMP_CODES (APP.py:51074, 51127)
    /sold_unsold_far3     the portal checks only that someone is logged in
                          (APP.py:52064); the bot keeps it to the reports list.
  The bot's own full-access list grants nothing extra here (the portal's
  lists decide), and the asker's code plus their alias codes are checked.

  REPORTS (each builder below is the portal function, ported line by line,
  same SQL, same buckets, same rounding):
    sold_unsold_stock       rpt_sold_unsold_stock_rows        APP.py:56319
    parking_stock           rpt_parking_stock_rows            APP.py:56486
    parking_pending         rpt_parking_pending_rows          APP.py:56751
    collection_outstanding  rpt_collection_outstanding_rows   APP.py:56826
    sales_percentage        rpt_sales_percentage_rows         APP.py:57079
    booking_chart           rpt_booking_chart_rows            APP.py:57603
       (month-close recorded sales: _rpt_rec_links / rpt_rec_build APP.py:57337-57506)
    agreement_pending       rpt_agreement_pending_rows        APP.py:57748
    collection_consolidated rpt_collection_consolidated_rows  APP.py:58210
    sales_consolidated      rpt_sales_consolidated_rows       APP.py:58481
       (rpt_live_sales_by_month APP.py:57542)
    target_achievement      rpt_target_achievement_rows       APP.py:58748
    lead_conversion         rpt_lc_month_metrics / _rpt_lc_derive APP.py:59189-59216
                            (Sangam; Prayag's frozen history is not carried)
    pending_refund          rpt_pending_refund_rows           APP.py:61794
    sold_unsold_far3        /sold_unsold_far3 tower rows      APP.py:52049
    inventory               /raw_sheet/data (rs_build_filters) APP.py:51101-51164
  Not carried (stay on the portal): sold_unsold / sold_unsold_combined
  (Prayag frozen + Sangam live workbook), daily_team (hand-typed log),
  booking_chart_full (the 8-sheet export).

Privacy: what the report page shows that role, never more. Customer names
appear only where the portal page lists them (booking chart, parking pending,
pending refund, a single flat on the raw sheet); mobiles, co-applicants,
e-mails and KYC are never read out. Files: PDF (pdf_report) or CSV --
openpyxl is not a bot dependency.

run_query has no parameter binding, so SQL literals here are only constants
and values this module validated (tower numbers, BHK types and statuses from
fixed lists, flat ids matching T<n> <floor><stack>, integer year/month).
"""

import csv
import io
import re
from datetime import date, datetime, timedelta

import tasks

NAME = "sales_reports"
PROMPT = ("- Sales reports (Sangam): sales_inventory answers stock questions (e.g. unsold 3 BHK in "
          "Tower 5, one flat's status/price); sales_report gives the portal's management reports with "
          "the same figures (collection outstanding, target vs achievement, booking chart, sales "
          "percentage, ...) and can send them as PDF or CSV. Quote figures as given; never estimate.")

DB = "alcove_sales"                       # SB_DB, APP.py:48366
PID = 16                                  # SB_PROJECT_ID_FILTER, APP.py:48357

# APP.py:48332-48352
SB_MENU_ALLOWED = {"AR002252", "AR000623", "AR002027", "AR002072", "AR000973", "AR000471", "AR000220"}
SB_VIEW_ONLY = {"AR001275", "AR000611", "AR000510", "AR002122", "AR001749", "AR000258", "AR000608",
                "AR002258", "AR002265"}
SB_VIEW_ALLOWED = SB_MENU_ALLOWED | SB_VIEW_ONLY
SB_REPORTS_ONLY = {"AR000045"}
SB_REPORTS_ALLOWED = SB_MENU_ALLOWED | SB_REPORTS_ONLY

# APP.py:56226-56245
RPT_TOWER_ORDER = [1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15, 16]
RPT_BHK_TYPES = ["1 BHK", "2 BHK", "3 BHK", "4 BHK"]
RPT_CATEGORY_LABELS = {"SIGNATURE": "Signature", "SUTEI": "Suits", "SERENITY": "Serenity"}
RPT_UNSOLD_PARKING_TABLE1_TOWERS = [1, 2, 3, 4, 9, 10, 11, 12]   # Signature + Suits
RPT_UNSOLD_PARKING_TABLE2_TOWERS = [5, 6, 7, 13, 14, 15, 16]     # Serenity
RPT_COLLECTION_PLOT_A_TOWERS = RPT_UNSOLD_PARKING_TABLE2_TOWERS
RPT_COLLECTION_PLOT_B_TOWERS = RPT_UNSOLD_PARKING_TABLE1_TOWERS
RPT_COLLECTION_SCHEME_2080 = "Unit Selected for 20:80 Scheme"
RPT_COLLECTION_SCHEME_4060 = "Unit Selected for 40:60 Scheme"
# SB_CATEGORY_BY_BLDG, APP.py:48677
SB_CATEGORY_BY_BLDG = {5: "SERENITY", 6: "SERENITY", 7: "SERENITY", 13: "SERENITY", 14: "SERENITY",
                       15: "SERENITY", 16: "SERENITY", 4: "SUTEI", 12: "SUTEI", 1: "SIGNATURE",
                       2: "SIGNATURE", 3: "SIGNATURE", 9: "SIGNATURE", 10: "SIGNATURE", 11: "SIGNATURE"}
STATUSES = ["Sold", "Unsold", "Not Open for Sale"]

# Target vs Achievement, APP.py:58652-58658
RPT_TA_LOTS = ["PRAYAG", "LOT_A", "LOT_B"]
RPT_TA_LOT_LABELS = {"PRAYAG": "New Kolkata-Prayag", "LOT_A": "New Kolkata-Sangam lot-A",
                     "LOT_B": "New Kolkata-Sangam lot-B"}

# Sales Consolidated, frozen Prayag figures, APP.py:58418-58446
_PRAYAG_BOOKINGS_BY_YEAR = {
    2018: [2, 151, 155, 67, 41, 41, 31, 43, 22, 27, 23, 46],
    2019: [17, 26, 15, 17, 37, 23, 12, 19, 15, 9, 17, 15],
    2020: [5, 7, 9, 0, 2, 12, 18, 25, 17, 24, 13, 15],
    2021: [15, 15, 11, 15, 1, 16, 18, 17, 15, 19, 8, 19],
    2022: [14, 4, 11, 5, 5, 6, 5, 5, 3, 8, 2, 2],
    2023: [3, 2, 1, 0, 3, 0, 1, 2, 2, 0, 0, 1],
    2024: [0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0],
    2025: [0] * 12,
    2026: [0] * 6,
}
_PRAYAG_VALUE_BY_YEAR = {
    2018: [4595500, 429647500, 422481500, 194717500, 126276500, 113723500,
           80718000, 124205000, 64833500, 78522500, 75384500, 131455500],
    2019: [50455000, 75335500, 47989500, 48448000, 106223500, 68535000,
           36295000, 55835000, 43453500, 21713000, 48784500, 42477000],
    2020: [13495000, 21533500, 24312500, 0, 6503000, 32553500,
           48703500, 70199500, 52790500, 84272000, 40883000, 45458500],
    2021: [52020000, 42341000, 30794000, 41505000, 3338000, 54575500,
           51031000, 52556500, 45423500, 54789500, 22623500, 55755500],
    2022: [42381000, 10730000, 37845000, 18138500, 17177000, 16751000,
           14837500, 15395000, 8872500, 20163500, 4725000, 6600000],
    2023: [11200500, 5619500, 3650000, 0, 9245000, 0,
           4075000, 8160000, 7825000, 0, 0, 4175000],
    2024: [0, 4435000, 0, 0, 0, 0, 0, 0, 0, 0, 4250000, 0],
    2025: [0] * 12,
    2026: [0] * 6,
}

# Collection Consolidated, frozen reference values, APP.py:58017-58058
_COLL_PRAYAG_BY_YEAR = {
    2018: [450000, 14149400, 49337481, 71176613, 61921908, 35439678,
           30960220, 19298971, 19452859, 14744301, 21387200, 127742320],
    2019: [49888183, 38784890, 31396495, 19362353, 18963027, 30871330,
           24929073, 40774797, 58636848, 48469655, 44966654, 70184041],
    2020: [85171434, 129009109, 104955456, 28051022, 22633929, 63400506,
           95669425, 93004787, 164776452, 159110709, 126070332, 89695591],
    2021: [100803990, 121232131, 124888254, 78263037, 94494223, 79931057,
           105720851, 86108183, 182392410, 101510603, 54088439, 71941193],
    2022: [65140143, 34195605, 51927893, 47111725, 42136846, 36039800,
           20880317, 16555407, 20517958, 8784393, 13817685, 11452622],
    2023: [4187550, 8506313, 3075000, 3285000, 7575336, 5390064,
           682500, 5137728, 8065000, 6946009, 5593, 100000],
    2024: [1000000, 603500, 7331500, 425000, 0, 189800,
           525000, 385000, 0, 0, 525000, 4002000],
    2025: [150000, 0, 100000, 100000, 0, 0, 0, 0, 450000, 0, 250000, 275000],
    2026: [525000, 0, 0, 0, 0, 0],
}
_COLL_SANGAM_BY_YEAR = {
    2018: [0] * 12,
    2019: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2060950, 6654222],
    2020: [6804377, 7549388, 9218749, 918230, 901410, 7337117,
           17019526, 13759890, 21579273, 21391613, 31973810, 58541679],
    2021: [47256867, 49502566, 53057983, 38081910, 34124033, 43196775,
           68600879, 61171096, 60812069, 44304272, 116822846, 90359192],
    2022: [107502621, 100823149, 155477480, 120488128, 128159635, 164541754,
           179320767, 161191604, 179254304, 124115752, 94697488, 169308133],
    2023: [163442461, 172962995, 175352232, 176511808, 159494458, 193259237,
           168471296, 222415147, 214181809, 181168533, 166232129, 188350910],
    2024: [199529440, 192964947, 185687068, 193446060, 171174066, 207376162,
           195346261, 312785129, 326318666, 142793120, 221308705, 241047147],
    2025: [340406680, 213179834, 230871198, 226459219, 264247475, 270697753,
           243360811, 264030129, 192504340, 205890935, 167799655, 195862512],
    2026: [180507930, 116729989, 191775905, 161295362, 140919197, 191154628],
}
RPT_COLLECTION_HISTORICAL = {}
for _y, _vals in _COLL_PRAYAG_BY_YEAR.items():
    for _i, _amt in enumerate(_vals):
        RPT_COLLECTION_HISTORICAL.setdefault((_y, _i + 1), [0, 0])[0] = _amt
for _y, _vals in _COLL_SANGAM_BY_YEAR.items():
    for _i, _amt in enumerate(_vals):
        RPT_COLLECTION_HISTORICAL.setdefault((_y, _i + 1), [0, 0])[1] = _amt

# Lead vs Conversion (Sangam), APP.py:59031, 59080-59100
RPT_LC_MARGIN_SANGAM = 0.1643
RPT_LC_SANGAM_AS_SENT = {
    (2026, 4): (18, 119822411, None), (2026, 5): (23, 153142500, None),
    (2026, 6): (31, 189580500, None), (2026, 7): (22, 147523000, None),
    (2026, 8): (19, 110908000, 6931750), (2026, 9): (26, 188600000, 6985185),
}
RPT_LC_SANGAM_LEADS_HIST = {
    (2019, 11): 1077, (2019, 12): 751, (2020, 1): 815, (2020, 2): 655, (2020, 3): 489,
    (2020, 4): 446, (2020, 5): 224, (2020, 6): 505, (2020, 7): 830, (2020, 8): 845, (2020, 9): 620,
    (2020, 10): 585, (2020, 11): 844, (2020, 12): 990, (2021, 1): 791, (2021, 2): 573, (2021, 3): 595,
    (2021, 4): 653, (2021, 5): 760, (2021, 6): 640, (2021, 7): 683, (2021, 8): 205, (2021, 9): 360,
    (2021, 10): 293, (2021, 11): 407, (2021, 12): 130, (2022, 1): 165, (2022, 2): 140, (2022, 3): 133,
    (2022, 4): 134, (2022, 5): 148, (2022, 6): 149, (2022, 7): 136, (2022, 8): 134, (2022, 9): 131,
    (2022, 10): 122, (2022, 11): 105, (2022, 12): 61, (2023, 1): 61, (2023, 2): 79, (2023, 3): 131,
    (2023, 4): 79, (2023, 5): 113, (2023, 6): 84, (2023, 7): 112, (2023, 8): 84, (2023, 9): 65,
    (2023, 10): 42, (2023, 11): 54, (2023, 12): 55, (2024, 1): 63, (2024, 2): 69, (2024, 3): 71,
    (2024, 4): 75, (2024, 5): 66, (2024, 6): 146, (2024, 7): 130, (2024, 8): 155, (2024, 9): 143,
    (2024, 10): 164, (2024, 11): 199, (2024, 12): 158, (2025, 1): 83, (2025, 2): 130, (2025, 3): 169,
    (2025, 4): 157, (2025, 5): 220, (2025, 6): 238, (2025, 7): 192, (2025, 8): 168, (2025, 9): 139,
    (2025, 10): 175, (2025, 11): 161, (2025, 12): 163, (2026, 1): 134, (2026, 2): 98, (2026, 3): 158,
    (2026, 4): 131, (2026, 5): 172, (2026, 6): 175,
}


# ── access ──────────────────────────────────────────────────────────────────
def _my_codes(scope):
    me = scope.me or {}
    return {str(c).upper() for c in [me.get("emp_code"), *(me.get("aliases") or [])] if c}


def can_reports(scope):
    return bool(scope.all_access or _my_codes(scope) & SB_REPORTS_ALLOWED)


def can_inventory(scope):
    return bool(scope.all_access or _my_codes(scope) & SB_VIEW_ALLOWED)


def can_menu(scope):
    return bool(_my_codes(scope) & SB_MENU_ALLOWED)


# ── helpers ─────────────────────────────────────────────────────────────────
def _q(sql, limit=400):
    return tasks._q(sql, database=DB, limit=limit)


def _i(v):
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _f(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _tower_num(v):
    """_rpt_ta_tower_num / _rpt_pr_tower_num, APP.py:58731, 61787."""
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def rpt_inr(n):
    """Indian digit grouping, no decimals (APP.py:56296)."""
    if n is None or n == "":
        return ""
    n = round(float(n))
    neg = n < 0
    s = str(abs(int(n)))
    if len(s) > 3:
        last3, rest = s[-3:], s[:-3]
        groups = []
        while len(rest) > 2:
            groups.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.insert(0, rest)
        s = ",".join(groups) + "," + last3
    return ("-" if neg else "") + s


def _to_date(v):
    """MySQL gives date/datetime; the MCP server gives ISO text."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _to_dt(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    s = str(v).strip().replace("T", " ")
    for n, fmt in ((19, "%Y-%m-%d %H:%M:%S"), (16, "%Y-%m-%d %H:%M"), (10, "%Y-%m-%d")):
        try:
            return datetime.strptime(s[:n], fmt)
        except ValueError:
            continue
    return None


def _now():
    return tasks.now()


def _ym(year, month):
    n = _now()
    y = int(year) if year else n.year
    m = int(month) if month else n.month
    if not (2018 <= y <= n.year + 1 and 1 <= m <= 12):
        raise tasks.ScopeError("Give a valid month (1-12) and year (2018 onwards).")
    return y, m


def _upto(year, month):
    """rpt_sc_upto (APP.py:58448): clamped to Jan 2018 .. the current month."""
    n = _now()
    try:
        ym = (int(year), int(month)) if year and month else (n.year, n.month)
    except (TypeError, ValueError):
        ym = (n.year, n.month)
    if not (1 <= ym[1] <= 12 and (2018, 1) <= ym <= (n.year, n.month)):
        ym = (n.year, n.month)
    return ym


def _table(columns, rows):
    return {"columns": columns, "rows": rows}


def _out(title, sections, summary=None, notes=""):
    return {"title": title, "sections": sections, "summary": summary or {}, "notes": notes}


# ═══════════════════════════════════════════════════════════════════════════
#  INVENTORY  (/raw_sheet/data, APP.py:51101-51164)
# ═══════════════════════════════════════════════════════════════════════════
_FLAT_RE = re.compile(r"^\s*T?\s*(\d{1,2})\s*[/ -]?\s*(\d{1,2})\s*([A-Za-z])\s*$")


def _flat_id(s):
    m = _FLAT_RE.match((s or "").upper())
    if not m:
        raise tasks.ScopeError(f"Give the flat as tower, floor and unit letter, e.g. 'T5 8K' (not '{s}').")
    return f"T{int(m.group(1))} {int(m.group(2))}{m.group(3).upper()}"


def _tower(v):
    t = _tower_num(str(v or "").upper().replace("TOWER", "").replace("T", "").strip())
    if t not in RPT_TOWER_ORDER:
        raise tasks.ScopeError(f"Sangam has towers {', '.join(map(str, RPT_TOWER_ORDER))}; not '{v}'.")
    return t


def _bhk(v):
    d = re.sub(r"\D", "", str(v or ""))
    b = f"{d} BHK" if d else ""
    if b not in RPT_BHK_TYPES:
        raise tasks.ScopeError("BHK type must be 1, 2, 3 or 4.")
    return b


# Inventory columns read out: the raw sheet's identity / area / pricing
# columns (RS_COLUMNS, APP.py:50940). Customer only for one named flat.
_INV_COLS = ["flat_id", "tower", "floor", "flat", "type", "status", "sba", "ca", "garden_area", "view",
             "base_price", "plc", "fec", "garden_price", "total_consideration", "scheme", "current_status",
             "construction_status"]


def inventory(scope, args):
    where = [f"project_id = {PID}"]
    flat = args.get("flat_id")
    if flat:
        fid = _flat_id(flat)
        cols = _INV_COLS + ["customer"]           # the raw sheet shows it to this role
        rows = _q(f"SELECT {', '.join(cols)} FROM {DB}.raw_sheet WHERE project_id = {PID} "
                  f"AND flat_id = '{fid}'", limit=1)
        if not rows:
            raise tasks.ScopeError(f"No flat {fid} in the Sangam raw sheet.")
        r = rows[0]
        for k in ("total_consideration", "base_price", "plc", "fec", "garden_price"):
            if r.get(k) not in (None, ""):
                r[k] = rpt_inr(r[k])
        return {"flat": r}
    if args.get("tower"):
        where.append(f"tower = '{_tower(args['tower'])}'")
    if args.get("bhk"):
        where.append(f"type = '{_bhk(args['bhk'])}'")
    st = args.get("status") or "Unsold"
    if st == "inventory_left":       # "Inventory Left" = Unsold + Not Open for Sale (APP.py:56322)
        where.append("status IN ('Unsold','Not Open for Sale')")
    elif st in STATUSES:
        where.append(f"status = '{st}'")
    elif st != "all":
        raise tasks.ScopeError("Status must be Sold, Unsold, Not Open for Sale, inventory_left or all.")
    w = " AND ".join(where)
    counts = _q(f"SELECT tower, type, status, COUNT(*) AS n, COALESCE(SUM(total_consideration),0) AS value "
                f"FROM {DB}.raw_sheet WHERE {w} GROUP BY tower, type, status", limit=500)
    by = sorted(({"tower": _i(r["tower"]), "type": r.get("type"), "status": r.get("status"),
                  "units": _i(r["n"]), "value": rpt_inr(r["value"])} for r in counts),
                key=lambda r: (r["tower"], str(r["type"]), str(r["status"])))
    out = {"filter": {"tower": args.get("tower"), "bhk": args.get("bhk"), "status": st},
           "total_units": sum(r["units"] for r in by), "by_tower_type_status": by}
    if args.get("list_units"):
        cols = [c for c in _INV_COLS if c not in ("scheme", "current_status")]
        units = _q(f"SELECT {', '.join(cols)} FROM {DB}.raw_sheet WHERE {w} "
                   f"ORDER BY CAST(tower AS UNSIGNED), CAST(floor AS UNSIGNED), flat_id", limit=150)
        for u in units:
            u["total_consideration"] = rpt_inr(u.get("total_consideration"))
            for k in ("base_price", "plc", "fec", "garden_price"):
                u.pop(k, None)
        out["units"] = units
        if out["total_units"] > len(units):
            out["units_note"] = f"First {len(units)} of {out['total_units']} shown; ask for a file for all."
    return out


def inventory_report(args):
    """The full filtered list for a file (same filters, no customer)."""
    where = [f"project_id = {PID}"]
    if args.get("tower"):
        where.append(f"tower = '{_tower(args['tower'])}'")
    if args.get("bhk"):
        where.append(f"type = '{_bhk(args['bhk'])}'")
    st = args.get("status") or "Unsold"
    if st == "inventory_left":
        where.append("status IN ('Unsold','Not Open for Sale')")
    elif st in STATUSES:
        where.append(f"status = '{st}'")
    cols = ["flat_id", "tower", "floor", "type", "status", "sba", "view", "total_consideration"]
    towers = [_tower(args["tower"])] if args.get("tower") else RPT_TOWER_ORDER
    base = [w for w in where if not w.startswith("tower")]
    rows = []
    for t in towers:            # one tower per query: long MCP answers get cut short
        rows += _q(f"SELECT {', '.join(cols)} FROM {DB}.raw_sheet WHERE {' AND '.join(base)} AND tower = '{t}' "
                   f"ORDER BY CAST(floor AS UNSIGNED), flat_id", limit=1000)
    data = [[r.get("flat_id"), r.get("tower"), r.get("floor"), r.get("type"), r.get("status"),
             r.get("sba"), r.get("view"), rpt_inr(r.get("total_consideration"))] for r in rows]
    return _out(f"Sangam inventory ({st})",
                [{"table": _table(["Flat", "Tower", "Floor", "Type", "Status", "SBA", "View",
                                   "Total Consideration"], data)}], {"units": len(rows)})


# ═══════════════════════════════════════════════════════════════════════════
#  REPORT BUILDERS (each mirrors its APP.py function, cited)
# ═══════════════════════════════════════════════════════════════════════════
def r_sold_unsold_stock(args):
    """rpt_sold_unsold_stock_rows, APP.py:56319."""
    total_by_tower, left_by_tower = {}, {}
    for r in _q(f"SELECT tower, type, COUNT(*) AS n FROM {DB}.raw_sheet WHERE project_id = {PID} "
                f"AND type IS NOT NULL GROUP BY tower, type", limit=500):
        total_by_tower.setdefault(_i(r["tower"]), {})[r["type"]] = _i(r["n"])
    for r in _q(f"SELECT tower, type, COUNT(*) AS n FROM {DB}.raw_sheet WHERE project_id = {PID} "
                f"AND status IN ('Unsold','Not Open for Sale') AND type IS NOT NULL "
                f"GROUP BY tower, type", limit=500):
        left_by_tower.setdefault(_i(r["tower"]), {})[r["type"]] = _i(r["n"])
    rows = []
    for t in RPT_TOWER_ORDER:
        category = SB_CATEGORY_BY_BLDG.get(t, "")
        present = [bt for bt in RPT_BHK_TYPES if total_by_tower.get(t, {}).get(bt)]
        inv_name = " & ".join(bt.replace(" ", "") for bt in present)
        if category == "SUTEI" and inv_name:
            inv_name = "BIGGER " + inv_name
        left = left_by_tower.get(t, {})
        single = present[0] if len(present) == 1 else None
        rows.append([t, RPT_CATEGORY_LABELS.get(category, category), inv_name,
                     left.get(single, 0) if single else "", left.get("2 BHK", 0),
                     left.get("3 BHK", 0), left.get("4 BHK", 0)])
    return _out("Sold Unsold Stock (Inventory Left = Unsold + Not Open for Sale)",
                [{"table": _table(["Tower", "Name", "Inventory", "Single type left", "2 BHK left",
                                   "3 BHK left", "4 BHK left"], rows)}])


def r_parking_stock(args):
    """rpt_parking_stock_rows, APP.py:56486."""
    reg = {}
    for r in _q(f"SELECT floor, tower, type, COUNT(*) AS total, SUM(allocated) AS allocated "
                f"FROM {DB}.parking_register WHERE project_id = {PID} AND floor IS NOT NULL "
                f"AND tower IS NOT NULL GROUP BY floor, tower, type", limit=1000):
        reg.setdefault((r["floor"], _tower_num(r["tower"])), {})[r["type"]] = _i(r["total"]) - _i(r["allocated"])
    unsold_flats = {}
    for r in _q(f"SELECT tower, status, COUNT(*) AS n FROM {DB}.raw_sheet WHERE project_id = {PID} "
                f"GROUP BY tower, status", limit=500):
        if r["status"] in ("Unsold", "Not Open for Sale"):
            unsold_flats[_i(r["tower"])] = unsold_flats.get(_i(r["tower"]), 0) + _i(r["n"])
    sold_no_parking = {_i(r["tower"]): _i(r["n"]) for r in _q(
        f"SELECT r.tower, COUNT(*) AS n FROM {DB}.raw_sheet r WHERE r.project_id = {PID} AND r.status = 'Sold' "
        f"AND NOT EXISTS (SELECT 1 FROM {DB}.parking_register p WHERE p.project_id = r.project_id "
        f"AND p.flat_id = r.flat_id AND p.allocated = 1) GROUP BY r.tower", limit=100)}

    def level(t, lv):
        d = reg.get((lv, t), {})
        dep, regv = d.get("Dependent", 0), d.get("Regular", 0)
        excl = d.get("Exclusive", 0) + d.get("Handicapped", 0)
        return [dep, regv, excl, dep + regv + excl]

    sections, cols = [], ["Tower", "Ground D/R/E", "Podium 1 D/R/E", "Podium 2 D/R/E", "Dependent",
                          "Regular", "Exclusive", "Total unsold parking", "Unsold flat stock",
                          "Sold flats without parking"]
    for label, towers in (("Signature + Suits", RPT_UNSOLD_PARKING_TABLE1_TOWERS),
                          ("Serenity", RPT_UNSOLD_PARKING_TABLE2_TOWERS)):
        rows, g = [], [0] * 6
        for t in towers:
            gr, p1, p2 = level(t, "Ground"), level(t, "Podium 1"), level(t, "Podium 2")
            dep, regv, excl = gr[0] + p1[0] + p2[0], gr[1] + p1[1] + p2[1], gr[2] + p1[2] + p2[2]
            vals = [dep, regv, excl, dep + regv + excl, unsold_flats.get(t, 0), sold_no_parking.get(t, 0)]
            g = [a + b for a, b in zip(g, vals)]
            rows.append([t, "/".join(map(str, gr[:3])), "/".join(map(str, p1[:3])),
                         "/".join(map(str, p2[:3]))] + vals)
        rows.append(["Grand Total", "", "", ""] + g)
        sections.append({"heading": label, "table": _table(cols, rows)})
    return _out("Unsold Parking Stock (D/R/E = Dependent/Regular/Exclusive incl. Handicapped)", sections)


def r_parking_pending(args):
    """rpt_parking_pending_rows, APP.py:56751 (page shows flat + customer)."""
    car = _q(f"SELECT m.booking_no, m.flat_id, m.customer_name, "
             f"IFNULL(m.ground_level,0)+IFNULL(m.level_1st_2nd,0) AS purchased, IFNULL(alloc.n,0) AS allocated "
             f"FROM {DB}.sales_booking_master m LEFT JOIN (SELECT flat_id, COUNT(*) AS n FROM {DB}.parking_register "
             f"WHERE project_id = {PID} AND allocated = 1 GROUP BY flat_id) alloc ON alloc.flat_id = m.flat_id "
             f"WHERE m.project_id = {PID} AND m.cancelled_at IS NULL "
             f"AND (IFNULL(m.ground_level,0)+IFNULL(m.level_1st_2nd,0)) > IFNULL(alloc.n,0) ORDER BY m.flat_id",
             limit=1000)
    tw = _q(f"SELECT m.booking_no, m.flat_id, m.customer_name, IFNULL(m.two_wheeler_parking,0) AS purchased, "
            f"IFNULL(alloc.n,0) AS allocated FROM {DB}.sales_booking_master m LEFT JOIN (SELECT flat_id, "
            f"COUNT(*) AS n FROM {DB}.two_wheeler_register WHERE project_id = {PID} AND allocated = 1 "
            f"GROUP BY flat_id) alloc ON alloc.flat_id = m.flat_id WHERE m.project_id = {PID} "
            f"AND m.cancelled_at IS NULL AND IFNULL(m.two_wheeler_parking,0) > IFNULL(alloc.n,0) "
            f"ORDER BY m.flat_id", limit=1000)
    cols = ["Booking No", "Flat", "Customer", "Purchased", "Allocated", "Gap"]

    def rows(rs):
        return [[r["booking_no"], r["flat_id"], r.get("customer_name"), _i(r["purchased"]), _i(r["allocated"]),
                 _i(r["purchased"]) - _i(r["allocated"])] for r in rs]
    return _out("Parking Allocation Pending",
                [{"heading": "4-Wheeler", "table": _table(cols, rows(car))},
                 {"heading": "Two-Wheeler", "table": _table(cols, rows(tw))}],
                {"four_wheeler_flats": len(car), "two_wheeler_flats": len(tw)})


def _plain():
    return (f"(scheme NOT IN ('{RPT_COLLECTION_SCHEME_2080}','{RPT_COLLECTION_SCHEME_4060}') "
            f"OR scheme IS NULL)")


def _agreement_counts_sql(extra):
    s2080, s4060, plain = RPT_COLLECTION_SCHEME_2080, RPT_COLLECTION_SCHEME_4060, _plain()
    return (f"SELECT bldg, COUNT(*) AS total_sold, "
            f"SUM(CASE WHEN scheme = '{s2080}' AND agreement_date IS NOT NULL THEN 1 ELSE 0 END) AS done_2080, "
            f"SUM(CASE WHEN scheme = '{s4060}' AND agreement_date IS NOT NULL THEN 1 ELSE 0 END) AS done_4060, "
            f"SUM(CASE WHEN {plain} AND agreement_date IS NOT NULL THEN 1 ELSE 0 END) AS done_plain, "
            f"SUM(CASE WHEN scheme = '{s2080}' AND agreement_date IS NULL THEN 1 ELSE 0 END) AS notdone_2080, "
            f"SUM(CASE WHEN scheme = '{s4060}' AND agreement_date IS NULL THEN 1 ELSE 0 END) AS notdone_4060, "
            f"SUM(CASE WHEN {plain} AND agreement_date IS NULL THEN 1 ELSE 0 END) AS notdone_plain, {extra} "
            f"FROM {DB}.sales_booking_master WHERE project_id = {PID} AND cancelled_at IS NULL GROUP BY bldg")


_COUNT_KEYS = ["total_sold", "done_2080", "done_4060", "done_plain", "notdone_2080", "notdone_4060",
               "notdone_plain"]


def r_collection_outstanding(args):
    """rpt_collection_outstanding_rows, APP.py:56826."""
    sql = _agreement_counts_sql(
        "COALESCE(SUM(total_due),0) AS demand_raised, "
        "COALESCE(SUM(CASE WHEN agreement_date IS NOT NULL AND total_amount_outstanding > 0 "
        "THEN total_amount_outstanding ELSE 0 END),0) AS outstanding, "
        "COALESCE(SUM(CASE WHEN agreement_date IS NOT NULL AND total_amount_outstanding < 0 "
        "THEN total_amount_outstanding ELSE 0 END),0) AS advance_done, "
        "COALESCE(SUM(CASE WHEN agreement_date IS NULL AND total_amount_outstanding < 0 "
        "THEN total_amount_outstanding ELSE 0 END),0) AS advance_notdone")
    by_tower = {_i(r["bldg"]): r for r in _q(sql, limit=100)}
    money = ["demand_raised", "outstanding", "advance_done", "advance_notdone", "grand_outstanding"]
    cols = ["Tower", "Total sold", "Agr. done 20:80", "Agr. done 40:60", "Agr. done std",
            "Not done 20:80", "Not done 40:60", "Not done std", "% not done", "Demand raised",
            "Outstanding vs demand", "Advance (agr. done)", "Grand total outstanding", "Advance (agr. not done)"]
    sections, grand, grand_done = [], {k: 0.0 for k in _COUNT_KEYS + money}, 0
    for label, towers in (("Plot 2 (A)", RPT_COLLECTION_PLOT_A_TOWERS), ("Plot 2 (B)", RPT_COLLECTION_PLOT_B_TOWERS)):
        rows, tot = [], {k: 0.0 for k in _COUNT_KEYS + money}
        for t in towers:
            r = by_tower.get(t, {})
            row = {k: _i(r.get(k)) for k in _COUNT_KEYS}
            row.update({k: _f(r.get(k)) for k in money[:-1]})
            row["grand_outstanding"] = row["outstanding"] + row["advance_done"]
            nd = row["notdone_2080"] + row["notdone_4060"] + row["notdone_plain"]
            pct = round(nd / row["total_sold"] * 100) if row["total_sold"] else 0
            grand_done += row["done_2080"] + row["done_4060"] + row["done_plain"]
            for k in tot:
                if k != "grand_outstanding":
                    tot[k] += row[k]
            rows.append([t] + [row[k] for k in _COUNT_KEYS] + [f"{pct}%"] +
                        [rpt_inr(row[k]) for k in ("demand_raised", "outstanding", "advance_done",
                                                   "grand_outstanding", "advance_notdone")])
        tot["grand_outstanding"] = tot["outstanding"] + tot["advance_done"]
        rows.append([f"Total - {label}"] + [int(tot[k]) for k in _COUNT_KEYS] + [""] +
                    [rpt_inr(tot[k]) for k in ("demand_raised", "outstanding", "advance_done",
                                               "grand_outstanding", "advance_notdone")])
        for k in grand:
            if k != "grand_outstanding":
                grand[k] += tot[k]
        sections.append({"heading": label, "table": _table(cols, rows)})
    grand["grand_outstanding"] = grand["outstanding"] + grand["advance_done"]
    summary = {"total_sold": int(grand["total_sold"]), "agreement_done": grand_done,
               **{k: rpt_inr(grand[k]) for k in money}}
    return _out("Collection Outstanding (snapshot today)", sections, summary)


def r_agreement_pending(args):
    """rpt_agreement_pending_rows, APP.py:57748."""
    sql = _agreement_counts_sql(
        "COALESCE(SUM(CASE WHEN agreement_date IS NULL THEN total_considration ELSE 0 END),0) "
        "AS notdone_consideration, "
        "COALESCE(SUM(CASE WHEN agreement_date IS NOT NULL AND total_amount_outstanding > 0 "
        "THEN total_amount_outstanding ELSE 0 END),0) AS amount_pending, "
        "COALESCE(SUM(CASE WHEN agreement_date IS NULL AND total_amount_outstanding < 0 "
        "THEN total_amount_outstanding ELSE 0 END),0) AS advance_received")
    by_tower = {_i(r["bldg"]): r for r in _q(sql, limit=100)}
    money = ["amount_not_done", "amount_pending", "advance_received", "amount_to_receive"]
    cols = ["Tower", "Total sold", "Agr. done 20:80", "Agr. done 40:60", "Agr. done std",
            "Not done 20:80", "Not done 40:60", "Not done std", "% not done",
            "Amount of agreement not done (20%)", "Pending vs demand post agreement",
            "Advance received", "Total to receive from customers"]
    sections, grand = [], {k: 0.0 for k in _COUNT_KEYS + money}
    for label, towers in (("Plot 2 (A)", RPT_COLLECTION_PLOT_A_TOWERS), ("Plot 2 (B)", RPT_COLLECTION_PLOT_B_TOWERS)):
        rows, tot = [], {k: 0.0 for k in _COUNT_KEYS + money}
        for t in towers:
            r = by_tower.get(t, {})
            row = {k: _i(r.get(k)) for k in _COUNT_KEYS}
            row["amount_not_done"] = _f(r.get("notdone_consideration")) * 0.20
            row["amount_pending"] = _f(r.get("amount_pending"))
            row["advance_received"] = _f(r.get("advance_received"))
            row["amount_to_receive"] = row["amount_pending"] + row["advance_received"] + row["amount_not_done"]
            nd = row["notdone_2080"] + row["notdone_4060"] + row["notdone_plain"]
            pct = round(nd / row["total_sold"] * 100) if row["total_sold"] else 0
            for k in tot:
                tot[k] += row[k]
            rows.append([t] + [row[k] for k in _COUNT_KEYS] + [f"{pct}%"] + [rpt_inr(row[k]) for k in money])
        rows.append([f"Total - {label}"] + [int(tot[k]) for k in _COUNT_KEYS] + [""] +
                    [rpt_inr(tot[k]) for k in money])
        for k in grand:
            grand[k] += tot[k]
        sections.append({"heading": label, "table": _table(cols, rows)})
    summary = {"total_sold": int(grand["total_sold"]),
               "agreement_not_done": int(grand["notdone_2080"] + grand["notdone_4060"] + grand["notdone_plain"]),
               **{k: rpt_inr(grand[k]) for k in money}}
    return _out("Agreement Pending", sections, summary)


def r_sales_percentage(args):
    """rpt_sales_percentage_rows, APP.py:57079."""
    by_tower = {_i(r["tower"]): r for r in _q(
        f"SELECT tower, COUNT(*) AS total_n, COALESCE(SUM(total_consideration),0) AS total_val, "
        f"SUM(CASE WHEN status = 'Sold' THEN 1 ELSE 0 END) AS sold_n, "
        f"COALESCE(SUM(CASE WHEN status = 'Sold' THEN total_consideration ELSE 0 END),0) AS sold_val, "
        f"SUM(CASE WHEN status IN ('Unsold','Not Open for Sale') THEN 1 ELSE 0 END) AS unsold_n, "
        f"COALESCE(SUM(CASE WHEN status IN ('Unsold','Not Open for Sale') THEN total_consideration ELSE 0 END),0) "
        f"AS unsold_val FROM {DB}.raw_sheet WHERE project_id = {PID} GROUP BY tower", limit=100)}
    cols = ["Tower", "Total units", "Total value", "Sold units", "Sold value", "Sold %",
            "Unsold units (incl. not open)", "Unsold value", "Unsold %"]
    keys = ["total_n", "total_val", "sold_n", "sold_val", "unsold_n", "unsold_val"]
    sections, grand = [], dict.fromkeys(keys, 0.0)
    for label, towers in (("Plot 2 (A)", RPT_COLLECTION_PLOT_A_TOWERS), ("Plot 2 (B)", RPT_COLLECTION_PLOT_B_TOWERS)):
        rows, tot = [], dict.fromkeys(keys, 0.0)
        for t in towers:
            r = by_tower.get(t, {})
            tn, sn, un = _i(r.get("total_n")), _i(r.get("sold_n")), _i(r.get("unsold_n"))
            row = {"total_n": tn, "total_val": _f(r.get("total_val")), "sold_n": sn,
                   "sold_val": _f(r.get("sold_val")), "unsold_n": un, "unsold_val": _f(r.get("unsold_val"))}
            for k in keys:
                tot[k] += row[k]
            rows.append([t, tn, rpt_inr(row["total_val"]), sn, rpt_inr(row["sold_val"]),
                         f"{round(sn / tn * 100) if tn else 0}%", un, rpt_inr(row["unsold_val"]),
                         f"{round(un / tn * 100) if tn else 0}%"])
        tn = tot["total_n"]
        rows.append([f"Total - {label}", int(tn), rpt_inr(tot["total_val"]), int(tot["sold_n"]),
                     rpt_inr(tot["sold_val"]), f"{round(tot['sold_n'] / tn * 100, 2) if tn else 0}%",
                     int(tot["unsold_n"]), rpt_inr(tot["unsold_val"]),
                     f"{round(tot['unsold_n'] / tn * 100, 2) if tn else 0}%"])
        for k in keys:
            grand[k] += tot[k]
        sections.append({"heading": label, "table": _table(cols, rows)})
    summary = {"total_units": int(grand["total_n"]), "sold_units": int(grand["sold_n"]),
               "unsold_units": int(grand["unsold_n"]), "total_value": rpt_inr(grand["total_val"]),
               "sold_value": rpt_inr(grand["sold_val"]), "unsold_value": rpt_inr(grand["unsold_val"])}
    return _out("Sales Percentage (Sold / Unsold by units and value)", sections, summary)


# ── recorded monthly sales (APP.py:57269-57600), ported unchanged ───────────
RPT_REC_FROM_MONTH = "2026-08"
RPT_REC_LEGACY_AS_OF = datetime(2026, 11, 5)
RPT_REC_TRANSFER_WINDOW = timedelta(days=90)
RPT_REC_RESALE_WINDOW = timedelta(days=7)
_RPT_REC_MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
_RPT_REC_FLAT_RE = re.compile(r"T\s*\d+\s*/?\s*\d+\s*[A-Z]\b", re.I)
_RPT_REC_TITLE_RE = re.compile(r"\b(MR|MRS|MS|SMT|SRI|SHRI|DR|MD)\b\.?")


def rpt_fmt_booking_date(d):
    if not d:
        return ""
    return f"{d.day}-{d.strftime('%b')}-{d.strftime('%y')}"


def _rpt_rec_month(month_of_booking, booking_date):
    mob = month_of_booking.strip() if isinstance(month_of_booking, str) else ""
    if _RPT_REC_MONTH_RE.fullmatch(mob):
        return mob
    return booking_date.strftime("%Y-%m") if booking_date else None


def _rpt_rec_name(s):
    return re.sub(r"[^A-Z]", "", _RPT_REC_TITLE_RE.sub("", (s or "").upper()))


def _rpt_rec_flat(s):
    s = re.sub(r"\(.*?\)", "", (s or "").upper())
    return re.sub(r"[\s/]", "", s)


def _nk(r):
    """_rpt_rec_name(customer_name). The MCP server withholds customer names,
    so _rpt_rec_load also reads the same normalisation done in SQL, hashed
    (name_key); either is only ever compared with itself."""
    if "customer_name" in r:
        return _rpt_rec_name(r.get("customer_name"))
    return r.get("name_key") or ""


def _rpt_as_date(v):
    if isinstance(v, datetime):
        return v.date()
    return v if isinstance(v, date) else None


def _rpt_rec_links(sbm_rows, bc_rows):
    """APP.py:57337, unchanged."""
    recs = {}
    for r in sbm_rows:
        d = dict(r)
        d["booking_date"] = _rpt_as_date(d.get("booking_date"))
        d["cx"] = None
        d["bc_only"] = False
        recs[int(d["booking_no"])] = d

    latest = {}
    for c in bc_rows:
        latest[int(c["booking_no"])] = c
    for bno, c in latest.items():
        rec = recs.get(bno)
        if rec is None:
            rec = recs[bno] = {
                "booking_no": bno, "booking_date": _rpt_as_date(c.get("booking_date")),
                "month_of_booking": c.get("month_of_booking"),
                "flat_id": c.get("flat_id"), "customer_name": c.get("customer_name"),
                "name_key": c.get("name_key"),
                "superbuilt": c.get("sba"), "builtup": c.get("built_up"),
                "carpet": c.get("carpet"), "total_considration": c.get("total_consideration"),
                "booking_agency": c.get("booking_agency"), "source_head": None,
                "sub_source": None, "bldg": c.get("tower"),
                "cancelled_at": c.get("cancellation_date"), "cx": None, "bc_only": True,
            }
        if rec.get("cancelled_at") is None:
            continue
        status = (c.get("cancellation_status") or "").strip()
        both = f"{status} {c.get('cancellation_type') or ''}".upper()
        if status == "ERP Issue":
            kind = "erp"
        elif "TRANSFER" in both:
            kind = "transfer"
        elif status == "Unit Resale":
            kind = "resale"
        else:
            kind = "cancel" if status else "unclassified"
        rec["cx"] = {"kind": kind,
                     "date": _rpt_as_date(c.get("cancellation_date")) or _rpt_as_date(rec["cancelled_at"]),
                     "remarks": c.get("remarks_for_cancellation") or ""}
    for rec in recs.values():
        if rec["cx"] is None and rec.get("cancelled_at") is not None:
            rec["cx"] = {"kind": "unclassified", "date": _rpt_as_date(rec["cancelled_at"]), "remarks": ""}

    recs = {b: r for b, r in recs.items() if not (r["cx"] and r["cx"]["kind"] == "erp")}

    by_name, by_flat = {}, {}
    for b, r in recs.items():
        if r["booking_date"]:
            by_name.setdefault(_nk(r), []).append(b)
            by_flat.setdefault(_rpt_rec_flat(r["flat_id"]), []).append(b)

    pred, claimed = {}, set()
    order = sorted((b for b, r in recs.items() if r["cx"] and r["booking_date"]),
                   key=lambda b: (recs[b]["cx"]["date"] or date.max, b))
    for b in order:
        old = recs[b]
        cx = old["cx"]
        when = cx["date"] or old["booking_date"]
        pick = None
        if cx["kind"] == "transfer":
            cands = [x for x in by_name.get(_nk(old), [])
                     if x != b and x not in claimed
                     and old["booking_date"] <= recs[x]["booking_date"] <= when + RPT_REC_TRANSFER_WINDOW]
            named = {_rpt_rec_flat(f) for f in _RPT_REC_FLAT_RE.findall(cx["remarks"])}
            cands = [x for x in cands if _rpt_rec_flat(recs[x]["flat_id"]) in named] or cands
            if cands:
                pick = min(cands, key=lambda x: (recs[x]["booking_date"], x))
        elif cx["kind"] in ("resale", "unclassified"):
            cands = [x for x in by_flat.get(_rpt_rec_flat(old["flat_id"]), [])
                     if x != b and x not in claimed and recs[x]["booking_date"] >= old["booking_date"]]
            if cx["kind"] == "unclassified":
                cands = [x for x in cands
                         if abs(float(recs[x]["total_considration"] or 0)
                                - float(old["total_considration"] or 0)) < 1
                         and abs(recs[x]["booking_date"] - when) <= RPT_REC_RESALE_WINDOW]
            if cands:
                pick = min(cands, key=lambda x: (abs(recs[x]["booking_date"] - when), x))
                if cx["kind"] == "unclassified":
                    cx["kind"] = "resale"
        if pick is not None:
            pred[pick] = b
            claimed.add(pick)
    return recs, pred


def rpt_rec_build(sbm_rows, bc_rows, from_month=RPT_REC_FROM_MONTH, legacy_as_of=RPT_REC_LEGACY_AS_OF):
    """APP.py:57432, unchanged."""
    recs, pred = _rpt_rec_links(sbm_rows, bc_rows)

    def root_of(b):
        seen = set()
        while b in pred and b not in seen:
            seen.add(b)
            b = pred[b]
        return b

    chains = {}
    for b in recs:
        chains.setdefault(root_of(b), []).append(b)

    def month_of(b):
        return _rpt_rec_month(recs[b].get("month_of_booking"), recs[b]["booking_date"])

    def legacy_counted(b):
        r = recs[b]
        mk = month_of(b)
        if r["bc_only"] or not mk or mk >= from_month:
            return False
        ca = r.get("cancelled_at")
        if not isinstance(ca, datetime) and ca is not None:
            ca = datetime(ca.year, ca.month, ca.day)
        return ca is None or ca >= legacy_as_of

    out = {}
    for root, members in chains.items():
        members.sort(key=lambda x: (recs[x]["booking_date"] or date.min, x))
        mk = month_of(root)
        if not mk:
            continue
        if mk < from_month:
            continue
        y, m = map(int, mk.split("-"))
        close = date(y + m // 12, m % 12 + 1, 1)
        at_close = [x for x in members
                    if recs[x]["booking_date"] and recs[x]["booking_date"] < close] or [root]
        rep = recs[at_close[-1]]
        cx = rep["cx"]
        if cx and cx["kind"] in ("cancel", "unclassified") and cx["date"] and cx["date"] < close:
            continue
        last = recs[members[-1]]
        note = ""
        if last is not rep:
            resold = any(recs[x]["cx"] and recs[x]["cx"]["kind"] == "resale" for x in members)
            note = (f"Resale to {last.get('customer_name') or 'a new buyer'}" if resold
                    else f"Transferred to {last['flat_id']}")
        if last["cx"] and last["cx"]["kind"] in ("cancel", "unclassified"):
            when = last["cx"]["date"]
            note = (note + "; " if note else "") + \
                f"Cancelled {rpt_fmt_booking_date(when) if when else ''}".strip()
        row = {k: v for k, v in rep.items() if k not in ("cx", "bc_only")}
        row["rec_note"] = note
        out.setdefault(mk, []).append(row)

    for b, r in recs.items():
        if legacy_counted(b):
            row = {k: v for k, v in r.items() if k not in ("cx", "bc_only")}
            row["rec_note"] = ""
            out.setdefault(month_of(b), []).append(row)

    for rows in out.values():
        rows.sort(key=lambda r: (r["booking_date"] or date.min, int(r["booking_no"])))
    return out


_NAME_KEY = (r"SHA2(REGEXP_REPLACE(REGEXP_REPLACE(UPPER(COALESCE(customer_name,'')), "
             r"'\\b(MR|MRS|MS|SMT|SRI|SHRI|DR|MD)\\b\\.?', ''), '[^A-Z]', ''), 256) AS name_key")


def _paged(select, table, key, where):
    """All rows, keyset-paged on `key`: the MCP server cuts long answers
    short without saying so, so keep asking until a page comes back empty."""
    out, last = [], -1
    for _ in range(200):
        page = _q(f"SELECT {select} FROM {DB}.{table} WHERE {where} AND {key} > {int(last)} "
                  f"ORDER BY {key} LIMIT 500", limit=500)
        if not page:
            break
        out += page
        last = max(_i(r[key]) for r in page)
    return out


def _rpt_rec_load():
    """_rpt_rec_load, APP.py:57509 (mobile / co-applicant not read: unused)."""
    sbm = _paged(f"booking_no, booking_date, month_of_booking, cancelled_at, flat_id, customer_name, "
                 f"{_NAME_KEY}, superbuilt, builtup, carpet, total_considration, booking_agency, source_head, "
                 f"sub_source, bldg", "sales_booking_master", "booking_no", f"project_id = {PID}")
    bc = _paged(f"id, booking_no, flat_id, customer_name, {_NAME_KEY}, booking_date, month_of_booking, "
                f"cancellation_date, cancellation_status, cancellation_type, remarks_for_cancellation, "
                f"total_consideration, sba, built_up, carpet, booking_agency, tower", "booking_cancellation",
                "id", f"project_id = {PID}")
    for r in sbm:
        r["booking_date"] = _to_date(r.get("booking_date"))
        r["cancelled_at"] = _to_dt(r.get("cancelled_at"))
    for r in bc:
        r["booking_date"] = _to_date(r.get("booking_date"))
        r["cancellation_date"] = _to_date(r.get("cancellation_date"))
    return sbm, bc


def rpt_recorded_sales_by_month():
    return rpt_rec_build(*_rpt_rec_load())


def rpt_recorded_sales_months_summary():
    out = {}
    for mk, rows in rpt_recorded_sales_by_month().items():
        y, m = map(int, mk.split("-"))
        out[(y, m)] = (len(rows), sum(float(r["total_considration"] or 0) for r in rows))
    return out


def rpt_live_sales_by_month():
    """APP.py:57542, unchanged."""
    recs, pred = _rpt_rec_links(*_rpt_rec_load())

    def month_of(x):
        return _rpt_rec_month(recs[x].get("month_of_booking"), recs[x]["booking_date"]) or ""

    out = {}
    for b, r in recs.items():
        if r["bc_only"] or r.get("cancelled_at") is not None or not r["booking_date"]:
            continue
        mk = month_of(b)
        if mk >= RPT_REC_FROM_MONTH and b in pred:
            root, seen = b, set()
            while root in pred and root not in seen:
                seen.add(root)
                root = pred[root]
            root_mk = month_of(root)
            if root_mk < RPT_REC_FROM_MONTH:
                continue
            mk = min(mk, root_mk)
        y, m = map(int, mk.split("-"))
        n, v = out.get((y, m), (0, 0.0))
        out[(y, m)] = (n + 1, v + float(r["total_considration"] or 0))
    return out


def r_booking_chart(args):
    """rpt_booking_chart_rows, APP.py:57603 (mobile / co-applicant left out)."""
    y, m = _ym(args.get("year"), args.get("month"))
    raw = rpt_recorded_sales_by_month().get(f"{y:04d}-{m:02d}", [])
    rows, total = [], 0.0
    for i, r in enumerate(raw, 1):
        val = float(r["total_considration"] or 0)
        total += val
        rows.append([i, rpt_fmt_booking_date(r["booking_date"]), r["flat_id"], r.get("customer_name") or "",
                     r.get("superbuilt"), rpt_inr(val), r.get("booking_agency"), r.get("source_head"),
                     r.get("sub_source"), r.get("rec_note")])
    rows.append(["", "", "", "Grand Total", "", rpt_inr(total), "", "", "", ""])
    label = datetime(y, m, 1).strftime("%B %Y")
    return _out(f"Booking Chart - {label}",
                [{"table": _table(["Sl", "Booking date", "Flat", "Customer", "SBA", "Total consideration",
                                   "Booking agency", "Source", "Sub-source", "Note"], rows)}],
                {"month": label, "bookings": len(raw), "total_consideration": rpt_inr(total)})


def r_target_achievement(args):
    """rpt_target_achievement_rows, APP.py:58748."""
    y, m = _ym(args.get("year"), args.get("month"))
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    by_tower = {}
    for r in rpt_recorded_sales_by_month().get(f"{y:04d}-{m:02d}", []):
        t = _tower_num(r["bldg"])
        by_tower[t] = by_tower.get(t, 0) + 1
    cxl = _q(f"SELECT booking_no, tower, cancellation_status FROM {DB}.booking_cancellation "
             f"WHERE project_id = {PID} AND YEAR(cancellation_date) = {y} AND MONTH(cancellation_date) = {m}",
             limit=1000)
    achieved_a = sum(n for t, n in by_tower.items() if t in RPT_COLLECTION_PLOT_A_TOWERS)
    achieved_b = sum(n for t, n in by_tower.items() if t in RPT_COLLECTION_PLOT_B_TOWERS)
    revive_a = revive_b = cancel_total = 0
    for r in cxl:
        status, t = r.get("cancellation_status"), _tower_num(r.get("tower"))
        if status == "Revived from Cancellation":
            if t in RPT_COLLECTION_PLOT_A_TOWERS:
                revive_a += 1
            elif t in RPT_COLLECTION_PLOT_B_TOWERS:
                revive_b += 1
        elif status in ("Cancellation Before Agreement", "Cancellation After Agreement"):
            cancel_total += 1

    def targets(yy, mm):        # rpt_ta_get_targets, APP.py:58718
        found = {r["lot"]: _i(r["target"]) for r in _q(
            f"SELECT lot, target FROM {DB}.sales_targets WHERE year = {yy} AND month = {mm}", limit=10)}
        return {lot: found.get(lot, 0) for lot in RPT_TA_LOTS}

    t_this, t_next = targets(y, m), targets(ny, nm)
    ach = [("PRAYAG", 0, 0), ("LOT_A", achieved_a, revive_a), ("LOT_B", achieved_b, revive_b)]
    rows = [[RPT_TA_LOT_LABELS[k], t_this[k], a, rv] for k, a, rv in ach]
    g = [sum(r[i] for r in rows) for i in (1, 2, 3)]
    rows.append(["Grand Total"] + g)
    this_l, next_l = date(y, m, 1).strftime("%B'%y"), date(ny, nm, 1).strftime("%B'%y")
    nrows = [[RPT_TA_LOT_LABELS[k], t_next[k]] for k in RPT_TA_LOTS]
    nrows.append(["Grand Total", sum(t_next.values())])
    return _out(f"Target vs Achievement - {this_l}",
                [{"heading": f"Achievement {this_l}", "table": _table(["Project / lot", "Target", "Achieved",
                                                                         "Revive"], rows)},
                 {"heading": f"Cancellations {this_l}", "text": f"Cancel: {cancel_total}"},
                 {"heading": f"Target {next_l}", "table": _table(["Project / lot", "Target"], nrows)}],
                {"month": this_l, "target": g[0], "achieved": g[1], "revive": g[2], "cancel": cancel_total,
                 "next_month_target": sum(t_next.values())},
                notes="Achieved = the month's bookings as recorded at month close, by lot (Lot A = Serenity "
                      "towers, Lot B = Signature + Suits). The portal has no per-team targets.")


def r_sales_consolidated(args):
    """rpt_sales_consolidated_rows, APP.py:58481 (Sangam live, Prayag frozen)."""
    uy, um = _upto(args.get("year"), args.get("month"))
    sangam = rpt_live_sales_by_month()
    sections, grand = [], [0, 0.0, 0, 0.0]
    for y in range(2018, uy + 1):
        last = 12 if y < uy else um
        pn, pv = _PRAYAG_BOOKINGS_BY_YEAR.get(y, [0] * 12), _PRAYAG_VALUE_BY_YEAR.get(y, [0] * 12)
        rows, tot = [], [0, 0.0, 0, 0.0]
        for m in range(1, last + 1):
            p_n = pn[m - 1] if m - 1 < len(pn) else 0
            p_v = pv[m - 1] if m - 1 < len(pv) else 0.0
            s_n, s_v = sangam.get((y, m), (0, 0.0))
            tot = [tot[0] + p_n, tot[1] + p_v, tot[2] + s_n, tot[3] + s_v]
            rows.append([date(y, m, 1).strftime("%b"), p_n, rpt_inr(p_v), s_n, rpt_inr(s_v), p_n + s_n,
                         rpt_inr(p_v + s_v)])
        rows.append([f"Total {y}", tot[0], rpt_inr(tot[1]), tot[2], rpt_inr(tot[3]), tot[0] + tot[2],
                     rpt_inr(tot[1] + tot[3])])
        grand = [a + b for a, b in zip(grand, tot)]
        sections.append({"heading": str(y), "table": _table(
            ["Month", "Prayag bookings", "Prayag value", "Sangam bookings", "Sangam value", "Total bookings",
             "Total value"], rows)})
    s_n, s_v = sangam.get((uy, um), (0, 0.0))
    return _out(f"Sales Consolidated up to {date(uy, um, 1).strftime('%B %Y')}", sections,
                {"up_to_month": date(uy, um, 1).strftime("%B %Y"), "that_month_sangam_bookings": s_n,
                 "that_month_sangam_value": rpt_inr(s_v), "grand_bookings": grand[0] + grand[2],
                 "grand_value": rpt_inr(grand[1] + grand[3])},
                notes="Sangam is live: bookings not cancelled today, in their original month.")


def r_collection_consolidated(args):
    """rpt_collection_consolidated_rows, APP.py:58210."""
    uy, um = _upto(args.get("year"), args.get("month"))
    live_by_month = {}
    for r in _q(f"SELECT project, YEAR(receipt_date) AS y, MONTH(receipt_date) AS m, "
                f"COALESCE(SUM(cheque_amt),0) AS amt FROM {DB}.collection_receipts "
                f"WHERE receipt_date IS NOT NULL GROUP BY project, y, m", limit=2000):
        key = (_i(r["y"]), _i(r["m"]))
        proj = (r.get("project") or "").upper()
        slot = live_by_month.setdefault(key, [None, None])
        if "SANGAM" in proj:
            slot[1] = (slot[1] or 0.0) + _f(r["amt"])
        elif "PRAYAG" in proj:
            slot[0] = (slot[0] or 0.0) + _f(r["amt"])
    sections, grand = [], [0.0, 0.0]
    for y in range(2018, uy + 1):
        last = 12 if y < uy else um
        rows, tot = [], [0.0, 0.0]
        for m in range(1, last + 1):
            lv, hv = live_by_month.get((y, m)), RPT_COLLECTION_HISTORICAL.get((y, m))
            p = lv[0] if lv and lv[0] is not None else (hv[0] if hv else 0.0)
            s = lv[1] if lv and lv[1] is not None else (hv[1] if hv else 0.0)
            tot = [tot[0] + p, tot[1] + s]
            rows.append([date(y, m, 1).strftime("%B %Y"), rpt_inr(p), rpt_inr(s), rpt_inr(p + s)])
        rows.append([f"Total {y}", rpt_inr(tot[0]), rpt_inr(tot[1]), rpt_inr(sum(tot))])
        grand = [grand[0] + tot[0], grand[1] + tot[1]]
        sections.append({"heading": str(y), "table": _table(["Month", "Prayag", "Sangam", "Total"], rows)})
    lv, hv = live_by_month.get((uy, um)), RPT_COLLECTION_HISTORICAL.get((uy, um))
    s_month = lv[1] if lv and lv[1] is not None else (hv[1] if hv else 0.0)
    p_month = lv[0] if lv and lv[0] is not None else (hv[0] if hv else 0.0)
    return _out(f"Collection Consolidated up to {date(uy, um, 1).strftime('%B %Y')}", sections,
                {"month": date(uy, um, 1).strftime("%B %Y"), "month_sangam": rpt_inr(s_month),
                 "month_prayag": rpt_inr(p_month), "month_receipts_uploaded": bool(lv),
                 "grand_prayag": rpt_inr(grand[0]), "grand_sangam": rpt_inr(grand[1])},
                notes="A month counts the receipts uploaded on the portal (collection_receipts); months "
                      "with no upload show the frozen reference figure (0 if none).")


def r_lead_conversion(args):
    """Sangam month: rpt_lc_month_metrics + _rpt_lc_derive, APP.py:59189-59216."""
    y, m = _ym(args.get("year"), args.get("month"))
    ov = _q(f"SELECT leads FROM {DB}.lead_conversion_leads WHERE project = 'SANGAM' AND year = {y} "
            f"AND month = {m}", limit=1)
    override = _i(ov[0]["leads"]) if ov and ov[0].get("leads") is not None else None
    hist = RPT_LC_SANGAM_LEADS_HIST.get((y, m))
    leads = override if override is not None else (hist if hist is not None else 0)
    sent = RPT_LC_SANGAM_AS_SENT.get((y, m))
    avg_sent = None
    if sent:
        transactions, revenue, avg_sent = sent
    else:
        transactions, revenue = rpt_recorded_sales_months_summary().get((y, m), (0, 0.0))
    revenue = float(revenue)
    conv = (transactions / leads * 100) if leads else 0.0
    avg = avg_sent if avg_sent else (revenue / transactions if transactions else 0.0)
    label = date(y, m, 1).strftime("%b-%y")
    row = [label, leads, transactions, f"{conv:.2f}%", rpt_inr(revenue), rpt_inr(avg),
           f"{RPT_LC_MARGIN_SANGAM * 100:.2f}%", rpt_inr(revenue * RPT_LC_MARGIN_SANGAM)]
    return _out(f"Lead vs Conversion - Sangam {label}",
                [{"table": _table(["Month", "Leads", "Transactions", "Conversion", "Revenue", "Avg sale",
                                   "Margin", "Profit"], [row])}],
                {"month": label, "leads": leads, "transactions": transactions, "conversion_pct": round(conv, 2),
                 "revenue": rpt_inr(revenue), "avg_sale": rpt_inr(avg),
                 "profit": rpt_inr(revenue * RPT_LC_MARGIN_SANGAM)})


def r_pending_refund(args):
    """rpt_pending_refund_rows, APP.py:61794 (both lots)."""
    allrows = _q(f"SELECT c.booking_date, c.flat_id, c.customer_name, c.cancellation_date, c.refund_requested_on, "
                 f"c.refund_amount_rs, c.cancellation_status, c.tower, v.derived_status AS unit_status_now, "
                 f"v.current_customer AS unit_customer_now FROM {DB}.booking_cancellation c "
                 f"LEFT JOIN {DB}.v_flat_current_status v ON v.project_id = c.project_id AND v.flat_id = c.flat_id "
                 f"WHERE c.project_id = {PID} AND c.is_reversal = 0 AND c.refund_amount_rs IS NOT NULL "
                 f"AND c.refund_amount_rs <> 0 AND c.refund_date IS NULL AND c.cancellation_status IN "
                 f"('Cancellation Before Agreement', 'Cancellation After Agreement')", limit=2000)
    sections, summary = [], {}
    for label, towers in (("Lot-A", RPT_COLLECTION_PLOT_A_TOWERS), ("Lot-B", RPT_COLLECTION_PLOT_B_TOWERS)):
        f = [r for r in allrows if _tower_num(r.get("tower")) in towers]
        f.sort(key=lambda r: _to_date(r.get("cancellation_date")) or date.min)
        rows, total = [], 0.0
        for i, r in enumerate(f, 1):
            amt = _f(r["refund_amount_rs"])
            total += amt
            cur = f"{r.get('unit_status_now') or ''}/{r.get('unit_customer_now') or ''}".strip("/")
            rows.append([i, rpt_fmt_booking_date(_to_date(r.get("booking_date"))), r.get("flat_id"),
                         r.get("customer_name"), rpt_fmt_booking_date(_to_date(r.get("cancellation_date"))),
                         rpt_fmt_booking_date(_to_date(r.get("refund_requested_on"))), rpt_inr(amt),
                         r.get("cancellation_status"), cur])
        rows.append(["", "", "", "Grand Total", "", "", rpt_inr(total), "", ""])
        sections.append({"heading": label, "table": _table(
            ["Sl", "Booking date", "Flat", "Customer", "Cancelled", "Refund requested", "Refund amount",
             "Cancellation", "Unit now"], rows)})
        summary[label] = {"count": len(f), "total": rpt_inr(total)}
    return _out("Pending Refund (calculated, not yet paid)", sections, summary)


_FAR3_COLS = [("tower_no", "Tower"), ("sold_units", "Sold units"), ("sold_area", "Sold area"),
              ("sold_total_value", "Sold value"), ("sold_avg_rate", "Sold avg rate"),
              ("unsold_units", "Unsold units"), ("unsold_area", "Unsold area"),
              ("unsold_total_value", "Unsold value"), ("unsold_avg_rate", "Unsold avg rate"),
              ("not_open_units", "Not open units"), ("not_open_value", "Not open value"),
              ("total_demand", "Total demand"), ("construction_status", "Construction status")]


def r_sold_unsold_far3(args):
    """/sold_unsold_far3 tower rows + not-open overlay + totals, APP.py:52064-52094."""
    rows = _q(f"SELECT * FROM {DB}.v_sold_unsold_far3 ORDER BY CAST(tower_no AS UNSIGNED)", limit=100)
    not_open = {_i(r["tower"]): r for r in _q(
        f"SELECT tower, COUNT(*) AS n, COALESCE(SUM(sba),0) AS area, COALESCE(SUM(total_consideration),0) AS value "
        f"FROM {DB}.raw_sheet WHERE project_id = {PID} AND status = 'Not Open for Sale' GROUP BY tower", limit=100)}
    for r in rows:
        no = not_open.get(_i(r["tower_no"]))
        r["not_open_units"] = _i(no["n"]) if no else 0
        r["not_open_area"] = _f(no["area"]) if no else 0.0
        r["not_open_value"] = _f(no["value"]) if no else 0.0
    totals = {}
    num = [c for c in (rows[0].keys() if rows else []) if c not in
           ("tower_no", "construction_status", "construction_percent")]
    for c in num:
        totals[c] = sum(_f(r.get(c)) for r in rows)
    if totals.get("sold_area"):
        totals["sold_avg_rate"] = round(totals["sold_total_value"] / totals["sold_area"], 2)
    if totals.get("unsold_area"):
        totals["unsold_avg_rate"] = round(totals["unsold_total_value"] / totals["unsold_area"], 2)

    def fmt(k, v):
        if k in ("tower_no", "construction_status"):
            return v
        if k.endswith("_units"):
            return _i(v)
        if k.endswith("_area") or k.endswith("_rate"):
            return round(_f(v), 2)
        return rpt_inr(v)
    data = [[fmt(k, r.get(k)) for k, _ in _FAR3_COLS] for r in rows]
    data.append(["Total"] + [fmt(k, totals.get(k)) for k, _ in _FAR3_COLS[1:-1]] + [""])
    return _out("Sold Unsold FAR-3 (per tower)", [{"table": _table([lbl for _, lbl in _FAR3_COLS], data)}],
                {k: fmt(k, totals.get(k)) for k in ("sold_units", "sold_total_value", "unsold_units",
                                                     "unsold_total_value", "not_open_units", "total_demand")})


REPORTS = {
    "sold_unsold_stock": r_sold_unsold_stock,
    "sales_percentage": r_sales_percentage,
    "collection_outstanding": r_collection_outstanding,
    "agreement_pending": r_agreement_pending,
    "parking_stock": r_parking_stock,
    "parking_pending": r_parking_pending,
    "booking_chart": r_booking_chart,
    "target_achievement": r_target_achievement,
    "sales_consolidated": r_sales_consolidated,
    "collection_consolidated": r_collection_consolidated,
    "lead_conversion": r_lead_conversion,
    "pending_refund": r_pending_refund,
    "sold_unsold_far3": r_sold_unsold_far3,
}
MENU_ONLY = {"parking_pending"}           # APP.py:56815
NOT_CARRIED = {"sold_unsold", "sold_unsold_combined", "daily_team", "booking_chart_full"}


# ── files ───────────────────────────────────────────────────────────────────
def _csv(rep):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([rep["title"]])
    for s in rep["sections"]:
        if s.get("heading"):
            w.writerow([])
            w.writerow([s["heading"]])
        if s.get("text"):
            w.writerow([s["text"]])
        t = s.get("table")
        if t:
            w.writerow(t["columns"])
            w.writerows(t["rows"])
    return buf.getvalue().encode("utf-8-sig")


def _pdf(rep, prepared_for):
    import pdf_report
    return pdf_report.build(rep["title"], "New Kolkata - Sangam" + (f" · {rep['notes']}" if rep.get("notes") else ""),
                            rep["sections"], prepared_for=prepared_for)


def _attach(rep, fmt, state, name, prepared_for):
    if fmt not in ("pdf", "csv") or len(state["files"]) >= 5:
        return None
    stamp = _now().strftime("%Y%m%d")
    fname = f"{name}_{stamp}.{fmt}"
    if fmt == "pdf":
        state["files"].append((_pdf(rep, prepared_for), fname, "application/pdf"))
    else:
        state["files"].append((_csv(rep), fname, "text/csv"))
    return fname


def _for_model(rep, max_rows=60):
    """The report as the model sees it: summary + tables (capped)."""
    out = {"title": rep["title"], "summary": rep["summary"]}
    if rep.get("notes"):
        out["notes"] = rep["notes"]
    secs = []
    for s in rep["sections"]:
        d = {k: v for k, v in s.items() if k != "table"}
        t = s.get("table")
        if t:
            d["columns"] = t["columns"]
            d["rows"] = t["rows"][:max_rows]
            if len(t["rows"]) > max_rows:
                d["more_rows"] = len(t["rows"]) - max_rows
        secs.append(d)
    out["sections"] = secs
    return out


# ── tools ───────────────────────────────────────────────────────────────────
_FILE = {"type": "string", "enum": ["none", "pdf", "csv"],
         "description": "Also send the report as a file (default none)."}

TOOLS = [
    {"name": "sales_inventory", "who": can_inventory,
     "description": "Sangam flat inventory from the Raw Sheet: counts by tower/BHK/status (default Unsold), "
                    "optionally the unit list, or one flat's status, area and price. Use for 'unsold 3BHK in "
                    "T5', 'is T9 1F sold', 'how many 2BHK left'.",
     "input_schema": {"type": "object", "properties": {
         "tower": {"type": "string", "description": "Tower number, e.g. '5' or 'T5'."},
         "bhk": {"type": "string", "description": "1, 2, 3 or 4 (BHK)."},
         "status": {"type": "string", "enum": ["Unsold", "Sold", "Not Open for Sale", "inventory_left", "all"],
                    "description": "inventory_left = Unsold + Not Open for Sale (the reports' stock)."},
         "flat_id": {"type": "string", "description": "One flat, e.g. 'T9 1F'."},
         "list_units": {"type": "boolean", "description": "Also list the matching units."},
         "send_file": _FILE},
         "additionalProperties": False}},
    {"name": "sales_report", "who": can_reports,
     "description": "A portal management report (Sangam), same figures as /reports: sold_unsold_stock, "
                    "sales_percentage, collection_outstanding (snapshot), agreement_pending, parking_stock, "
                    "parking_pending, booking_chart (month), target_achievement (month, by lot), "
                    "sales_consolidated / collection_consolidated (up to a month), lead_conversion (month), "
                    "pending_refund, sold_unsold_far3. Optionally sends it as PDF or CSV.",
     "input_schema": {"type": "object", "properties": {
         "report": {"type": "string", "enum": sorted(REPORTS)},
         "year": {"type": "integer"}, "month": {"type": "integer", "description": "1-12; default this month."},
         "send_file": _FILE},
         "required": ["report"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    who = (scope.me or {}).get("name") or (scope.me or {}).get("emp_code")
    fmt = (args.get("send_file") or "none").lower()
    if name == "sales_inventory":
        if not can_inventory(scope):
            raise tasks.ScopeError("The Raw Sheet is open only to the Sales Booking team.")
        out = inventory(scope, args)
        if fmt in ("pdf", "csv") and not args.get("flat_id"):
            out["file"] = _attach(inventory_report(args), fmt, state, "sangam_inventory", who)
        return out
    if name == "sales_report":
        if not can_reports(scope):
            raise tasks.ScopeError("Sales reports are open only to the portal's Reports list.")
        key = args.get("report")
        if key in NOT_CARRIED:
            raise tasks.ScopeError("That report is only on the portal (Reports).")
        fn = REPORTS.get(key)
        if not fn:
            raise tasks.ScopeError(f"Unknown report '{key}'.")
        if key in MENU_ONLY and not can_menu(scope):
            raise tasks.ScopeError("Parking Pending is open only to the Sales Booking team.")
        rep = fn(args)
        out = _for_model(rep)
        if fmt in ("pdf", "csv"):
            out["file"] = _attach(rep, fmt, state, key, who)
        return out
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
