"""
Cost sheet / quote (Investment Sheet) for New Kolkata - Sangam units.

Mirrors New Intrasite V2/APP.py (portal commit in vendor/SOURCE_COMMIT):
  /cost_sheet, /cost_sheet/flats, /cost_sheet/data   APP.py:55133-55203
      access: session emp_code in SB_MENU_ALLOWED_EMP_CODES (APP.py:55138,
      55173, 55190; list at APP.py:48332)
  cs_build_sheet() and its helpers                     APP.py:54785-55130
  /quote/units (what the public form offers)           APP.py:56036-56071
  /quote/submit (price, PDF, log to cost_sheet_request) APP.py:56074-56129
  csp_log_request / csp_set_wa_status                  APP.py:55940-55979
  csp_render_pdf (the printed INVESTMENT SHEET)        APP.py:55463-55812,
      copied below unchanged except the logo path (vendor/intrasite/static).

The public /quote form is login-free on the portal; the bot gives these tools
only to the /cost_sheet list (SB_MENU_ALLOWED_EMP_CODES), the internal page
with the same figures. Nothing is ever sent to a customer: the PDF goes back
to the asker only. Logging a quote to cost_sheet_request (as /quote/submit
does) is a confirmed write (prepare_quote_log -> ACTIONS["log"]).

Every figure is read live (database alcove_sales) through tasks._q. SQL
literals are only values this module validated: tower numbers from the
fixed tower list and flat ids matching T<n> <floor><stack>.
"""

import io
import os
import re
import uuid
from datetime import datetime
from pathlib import Path

import features
import tasks

NAME = "quote"
PROMPT = ("- Cost sheet / quote (Sangam only): quote_units lists towers and the units a quote can be "
          "given for; quote_cost_sheet prices one unit with chosen parking and sends the Investment "
          "Sheet PDF to the asker; prepare_quote_log records the quote against a Salesforce Lead ID "
          "and customer mobile like the portal's /quote (asker confirms). Never send it to customers.")

DB = "alcove_sales"                       # SB_DB, APP.py:48366
PROJECT_ID = 16                           # SB_PROJECT_ID_FILTER, APP.py:48357
_PORTAL_ROOT = str(Path(__file__).resolve().parent.parent / "vendor" / "intrasite")

# SB_MENU_ALLOWED_EMP_CODES, APP.py:48332 (the /cost_sheet gate). Keep in step.
SB_MENU_ALLOWED_EMP_CODES = {
    "AR002252", "AR000623", "AR002027", "AR002072", "AR000973", "AR000471", "AR000220",
}

# SBS_TOWER_LAYOUT keys (APP.py:53117) and SB_CATEGORY_BY_BLDG (APP.py:48677).
TOWERS = ["1", "2", "3", "4", "5", "6", "7", "9", "10", "11", "12", "13", "14", "15", "16"]
SB_CATEGORY_BY_BLDG = {
    5: "SERENITY", 6: "SERENITY", 7: "SERENITY", 13: "SERENITY",
    14: "SERENITY", 15: "SERENITY", 16: "SERENITY",
    4: "SUTEI", 12: "SUTEI",
    1: "SIGNATURE", 2: "SIGNATURE", 3: "SIGNATURE",
    9: "SIGNATURE", 10: "SIGNATURE", 11: "SIGNATURE",
}

# APP.py:54570-54589
CS_STOCK_BUCKETS = [
    ("gr_regular",       "GR. FLOOR",     "Regular",   ["ground_level_independent"]),
    ("gr_dependent",     "GR. FLOOR",     "Dependent", ["ground_level_dependent"]),
    ("podium_regular",   "1st/2nd Level", "Regular",   ["level_1st_2nd_independent"]),
    ("podium_dependent", "1st/2nd Level", "Dependent", ["level_1st_2nd_dependent"]),
    ("exclusive",        "Other's",       "Exclusive", ["ground_level", "level_1st_2nd"]),
    ("visitor",          "Other's",       "Visitor",   []),
    ("two_wheeler",      "Two Wheeler",   "Total",     ["two_wheeler_parking"]),
]
CS_STOCK_COLUMNS = [b[0] for b in CS_STOCK_BUCKETS]
CS_PARKING_ROWS = [
    ("exclusive",   "Exclusive Parking",   "exclusive",   ["exclusive"]),
    ("independent", "Independent Parking", "independent", ["gr_regular", "podium_regular"]),
    ("dependent",   "Dependent Parking",   "dependent",   ["gr_dependent", "podium_dependent"]),
    ("two_wheeler", "Two Wheeler Parking", "two_wheeler", ["two_wheeler"]),
]
CS_PAYMENT_TYPES = ["General", "Construction Linked", "Down Payment"]
CS_SLAB_TOKEN, CS_SLAB_BOOKING, CS_SLAB_AGREEMENT = 1, 2, 3
CSP_PARKING_ORDER = ["independent", "dependent", "exclusive", "two_wheeler"]   # APP.py:55283
CSP_PARKING_LABELS = {k: lbl for k, lbl, _rate, _buckets in CS_PARKING_ROWS}
CSP_MAX_PARKING = 3                                                             # APP.py:55271
CSP_LEAD_ID_RE = re.compile(r"[Ll]-(\d{2})\s*/\s*(\d{2})\s*/\s*(\d{4})\s*-\s*(\d{1,10})")  # APP.py:55325
_FLAT_RE = re.compile(r"^T(\d{1,2}) (\d{1,2}[A-Z])$")


def _codes(scope):
    me = scope.me or {}
    return {str(c).upper() for c in [me.get("emp_code"), *(me.get("aliases") or [])] if c}


def can_cost_sheet(scope):
    """/cost_sheet's own gate (APP.py:55138): emp_code in SB_MENU_ALLOWED_EMP_CODES."""
    return bool(_codes(scope) & SB_MENU_ALLOWED_EMP_CODES)


# ── value helpers (APP.py:49170-49205) ──────────────────────────────────────
def _sb_text(v):
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _sb_num(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _sb_int(v):
    n = _sb_num(v)
    return None if n is None else int(n)


def sb_bldg_number(bldg):                  # APP.py:48686
    s = (str(bldg) if bldg is not None else "").strip()
    return int(s) if s.isdigit() else None


# ── amount in words, Indian numbering (APP.py:54700-54760) ──────────────────
_CS_ONES = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight",
            "Nine", "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen",
            "Sixteen", "Seventeen", "Eighteen", "Nineteen"]
_CS_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy",
            "Eighty", "Ninety"]


def _cs_two(n):
    if n < 20:
        return _CS_ONES[n]
    return (_CS_TENS[n // 10] + ((" " + _CS_ONES[n % 10]) if n % 10 else "")).strip()


def _cs_three(n):
    if n >= 100:
        rest = n % 100
        return _CS_ONES[n // 100] + " Hundred" + ((" " + _cs_two(rest)) if rest else "")
    return _cs_two(n)


def _cs_indian(n):
    if n <= 0:
        return ""
    out = []
    if n >= 10 ** 7:
        out.append(_cs_indian(n // 10 ** 7) + " Crore")
        n %= 10 ** 7
    if n >= 10 ** 5:
        out.append(_cs_two(n // 10 ** 5) + " Lakh")
        n %= 10 ** 5
    if n >= 1000:
        out.append(_cs_two(n // 1000) + " Thousand")
        n %= 1000
    if n:
        out.append(_cs_three(n))
    return " ".join(p for p in out if p)


def cs_words_inr(amount):
    val = float(amount or 0)
    rupees = int(val)
    paise = int(round((val - rupees) * 100))
    if paise == 100:
        rupees, paise = rupees + 1, 0
    if not rupees and not paise:
        return "Rupees Zero Only"
    words = "Rupees " + (_cs_indian(rupees) if rupees else "Zero")
    if paise:
        words += f" and {_cs_indian(paise)} Paise"
    return words + " Only"


# ── slab percentages (APP.py:54763-54790) ───────────────────────────────────
def _cs_pct(text):
    s = (text or "").strip()
    if not s or "%" not in s:
        return None
    try:
        return float(s.replace("%", "").strip()) / 100.0
    except ValueError:
        return None


def _cs_flat_amounts(text):
    nums = []
    for p in [p.strip() for p in (text or "").split("/") if p.strip()]:
        n = _sb_num(p.replace(",", ""))
        if n is not None:
            nums.append(n)
    return nums


def _cs_is_1bhk(bhk_type):
    return "1" in re.sub(r"[^0-9]", "", str(bhk_type or ""))[:1]


_CS_UNIT_RE = re.compile(r'^(\d+)\s*([A-Za-z]+)$')


def cs_split_unit(unit):
    mt = _CS_UNIT_RE.match((unit or "").strip())
    return (int(mt.group(1)), mt.group(2).upper()) if mt else (None, None)


# ── input checks ────────────────────────────────────────────────────────────
def _tower(raw):
    d = re.sub(r"\D", "", str(raw or ""))
    t = str(int(d)) if d else ""
    if t not in TOWERS:
        raise tasks.ScopeError(f"Sangam towers are {', '.join('T' + x for x in TOWERS)}; "
                               f"'{raw}' is not one of them.")
    return t


def _flat_id(tower, unit):
    u = str(unit or "").strip().upper()
    m = re.match(r"^T(?:OWER)?\s*(\d{1,2})[\s\-_/]+(\S.*)$", u)     # "T4 24B" given as the unit
    if m:
        tower, u = m.group(1), m.group(2)
    t = _tower(tower)
    u = re.sub(r"[\s\-]+", "", u)
    fid = f"T{t} {u}"
    if not _FLAT_RE.match(fid):
        raise tasks.ScopeError(f"Give the unit as floor + stack, e.g. 24B (not '{unit}').")
    return fid


def csp_collect_nos(getter):                 # APP.py:55442
    return {k: max(0, min(CSP_MAX_PARKING, _sb_int(getter(k)) or 0)) for k in CSP_PARKING_ORDER}


def csp_clean_lead_id(raw):                  # APP.py:55335
    lead = (raw or "").strip() if isinstance(raw, str) else ""
    m = CSP_LEAD_ID_RE.fullmatch(lead)
    return "L-{} / {} / {}-{}".format(*m.groups()) if m else None


def csp_clean_mobile(raw):                   # APP.py:55431 (normalize_number APP.py:11548)
    n = re.sub(r"\D", "", str(raw or ""))
    if len(n) == 10:
        n = "91" + n
    elif n.startswith("0") and len(n) == 11:
        n = "91" + n[1:]
    if len(n) == 12 and n.startswith("91"):
        return n
    return n if 10 <= len(n) <= 15 else None


def _csp_money(v):                           # APP.py:55419
    n = _sb_num(v)
    if n is None:
        return ""
    return f"{round(float(n)):,}"


def _q(sql, limit=400):
    return tasks._q(sql, database=DB, limit=limit)


# ── lookups (APP.py:54785-54990) ────────────────────────────────────────────
def cs_flats(tower):
    t = _tower(tower)
    rows = _q(f"SELECT flat_id, flat, floor, status FROM {DB}.raw_sheet "
              f"WHERE project_id = {PROJECT_ID} AND flat_id LIKE 'T{t} %'", limit=1000)
    out = []
    for r in rows:
        label = _sb_text(r.get("flat")) or (r.get("flat_id") or "").split(" ", 1)[-1]
        floor, stack = cs_split_unit(label)
        if floor is None:
            floor = _sb_int(r.get("floor"))
        out.append({"flat_id": r.get("flat_id"), "flat": label, "status": r.get("status"),
                    "_k": (0, floor, stack or "") if floor is not None else (1, 0, label or "")})
    out.sort(key=lambda f: f["_k"])
    for f in out:
        del f["_k"]
    return out


def held_flats():
    """unit_hold rows still active, as /quote/units reads them (APP.py:56052)."""
    return {r.get("flat_id") for r in _q(f"SELECT flat_id FROM {DB}.unit_hold WHERE is_active = 1",
                                          limit=2000)}


def quotable(flat, held):
    """The public form's filter (APP.py:56060-56065)."""
    if (flat.get("status") or "").strip().lower() in ("sold", "booked", "not open for sale"):
        return False
    return flat.get("flat_id") not in held


def cs_parking_matrix(tower):
    t = _tower(tower)
    reg_total = {b: None for b in CS_STOCK_COLUMNS}
    by_level = {r.get("level"): r for r in _q(
        f"SELECT level, COALESCE(SUM(regular_total),0) AS regular_total, "
        f"COALESCE(SUM(dependent_total),0) AS dependent_total "
        f"FROM {DB}.v_parking_stock WHERE tower = '{t}' GROUP BY level")}
    gr = by_level.get("Gr. Floor", {})
    podium = by_level.get("1st/2nd Level", {})
    reg_total["gr_regular"] = gr.get("regular_total")
    reg_total["gr_dependent"] = gr.get("dependent_total")
    reg_total["podium_regular"] = podium.get("regular_total")
    reg_total["podium_dependent"] = podium.get("dependent_total")
    by_type = {r.get("type"): r.get("n") for r in _q(
        f"SELECT type, COUNT(*) AS n FROM {DB}.parking_register "
        f"WHERE project_id = {PROJECT_ID} AND tower = '{t}' "
        f"AND type IN ('Exclusive','Visitor') GROUP BY type")}
    reg_total["exclusive"] = by_type.get("Exclusive")
    reg_total["visitor"] = by_type.get("Visitor")
    tw = _q(f"SELECT COALESCE(SUM(total_spots),0) AS n FROM {DB}.v_two_wheeler_stock WHERE tower = '{t}'",
            limit=1)
    reg_total["two_wheeler"] = (tw[0] if tw else {}).get("n")
    ov = _q(f"SELECT * FROM {DB}.parking_stock WHERE tower = '{t}'", limit=1)
    override = ov[0] if ov else {}
    sums = ", ".join(f"COALESCE(SUM({c}),0) AS {c}" for _b, _g, _c, cols in CS_STOCK_BUCKETS for c in cols)
    tk = _q(f"SELECT {sums} FROM {DB}.sales_booking_master WHERE project_id = {PROJECT_ID} "
            f"AND cancelled_at IS NULL AND flat_id LIKE 'T{t} %'", limit=1)
    taken = tk[0] if tk else {}

    total, allocated, free, source, incomplete = {}, {}, {}, {}, {}
    for bucket, _grp, _col, cols in CS_STOCK_BUCKETS:
        o = _sb_num(override.get(bucket))
        rt = _sb_num(reg_total.get(bucket))
        if o is not None:
            total[bucket], source[bucket] = int(o), "override"
        elif rt is not None:
            total[bucket], source[bucket] = int(rt), "register"
        else:
            total[bucket], source[bucket] = None, "unknown"
        allocated[bucket] = int(sum(float(taken.get(c) or 0) for c in cols))
        if total[bucket] is None:
            free[bucket], incomplete[bucket] = None, False
        else:
            remainder = total[bucket] - allocated[bucket]
            incomplete[bucket] = remainder < 0
            free[bucket] = None if remainder < 0 else remainder
    return {"tower": t, "total": total, "allocated": allocated, "free": free,
            "source": source, "incomplete": incomplete}


def cs_parking_rates(tower):
    rows = _q(f"SELECT * FROM {DB}.parking_price WHERE tower = '{_tower(tower)}'", limit=1)
    return rows[0] if rows else {}


def cs_flat_row(flat_id):
    if not _FLAT_RE.match(flat_id or ""):
        return None
    rows = _q(f"SELECT r.*, v.derived_status FROM {DB}.raw_sheet r "
              f"LEFT JOIN {DB}.v_flat_current_status v ON v.project_id = r.project_id "
              f"AND v.flat_id = r.flat_id WHERE r.project_id = {PROJECT_ID} AND r.flat_id = '{flat_id}'",
              limit=1)
    return rows[0] if rows else None


def cs_slabs(total_consideration, bhk_type, construction_pct):
    is_1bhk = _cs_is_1bhk(bhk_type)
    done_pct = _sb_num(construction_pct) or 0
    out = []
    for r in _q(f"SELECT * FROM {DB}.price_slab ORDER BY seq", limit=100):
        pct = _cs_pct(r.get("slab_pct"))
        need = _cs_pct(r.get("construction_pct"))
        amount = round(float(total_consideration or 0) * pct, 2) if pct is not None else None
        if amount is None:
            flats = _cs_flat_amounts(r.get("slab_pct"))
            if flats:
                amount = flats[0] if (is_1bhk or len(flats) == 1) else flats[1]
        out.append({"seq": int(_sb_num(r.get("seq")) or 0),
                    "label": r.get("label_1bhk") if is_1bhk else r.get("label_23bhk"),
                    "slab_pct": r.get("slab_pct"), "construction_pct": r.get("construction_pct"),
                    "amount": amount, "achieved": need is None or done_pct >= need})
    return out


def cs_build_sheet(flat_id, nos, pay_type=None):
    """APP.py:54990 cs_build_sheet, figure for figure."""
    row = cs_flat_row(flat_id)
    if not row:
        raise tasks.ScopeError(f"{flat_id} is not in the Raw Sheet for this project.")
    tower_no = sb_bldg_number((flat_id or "").split(" ")[0].lstrip("Tt")) or sb_bldg_number(row.get("tower"))
    unit = (flat_id or "").split(" ", 1)[-1]
    _floor, letter = cs_split_unit(unit)
    matrix = cs_parking_matrix(tower_no)
    rates = cs_parking_rates(tower_no)

    parking, parking_total = {}, 0.0
    for key, label, rate_col, buckets in CS_PARKING_ROWS:
        qty = int(_sb_num(nos.get(key)) or 0)
        rate = _sb_num(rates.get(rate_col))
        amount = round(qty * (rate or 0), 2)
        parking_total += amount
        spare, known = 0, False
        for b in buckets:
            if matrix["incomplete"][b]:
                known = True
            elif matrix["free"][b] is not None:
                known = True
                spare += matrix["free"][b]
        parking[key] = {"label": label, "nos": qty, "rate": rate, "amount": amount,
                        "available": (spare > 0) if known else None, "stock_known": known}

    base = _sb_num(row.get("base_price"))
    garden_price = _sb_num(row.get("garden_price"))
    floor_rise = _sb_num(row.get("fec"))
    plc = _sb_num(row.get("plc"))
    apartment = round(sum(v or 0 for v in (base, garden_price, floor_rise, plc)), 2)
    total = round(apartment + parking_total, 2)

    bhk = _sb_text(row.get("type"))
    constr_pct = _sb_num(row.get("construction_percent3")) or _sb_num(row.get("construction_percent"))
    slabs = cs_slabs(total, bhk, constr_pct)
    by_seq = {s["seq"]: s for s in slabs}
    token_slab = by_seq.get(CS_SLAB_TOKEN, {})
    token = _sb_num(row.get("token")) or token_slab.get("amount")
    booking_slab_amount = (by_seq.get(CS_SLAB_BOOKING) or {}).get("amount") or 0
    booking = round(booking_slab_amount - (token or 0), 2)
    cumulative_achieved = sum(s["amount"] or 0 for s in slabs
                              if s["seq"] >= CS_SLAB_BOOKING and s["achieved"] and s["amount"] is not None)
    agreement = round(cumulative_achieved - (token or 0) - booking, 2)
    demand = round(sum(v or 0 for v in (token, booking, agreement)), 2)
    constr_status = _sb_text(row.get("construction_status"))

    return {
        "timestamp": tasks.now().strftime("%d-%b-%y %I:%M %p"),
        "flat": {
            "flat_id": row.get("flat_id"),
            "tower_no": tower_no,
            "tower_label": f"Tower {tower_no}" if tower_no else _sb_text(row.get("tower")),
            "flat_type": letter or _sb_text(row.get("flat")),
            "bhk_type": bhk,
            "sba": _sb_num(row.get("sba")),
            "category": SB_CATEGORY_BY_BLDG.get(tower_no or 0, ""),
            "status": _sb_text(row.get("derived_status")) or _sb_text(row.get("status")) or "Unsold",
            "scheme": _sb_text(row.get("scheme")) or "No Scheme",
            "view": _sb_text(row.get("view")),
            "construction_status": constr_status,
            "construction_pct": constr_pct,
            "construction_label": constr_status,
            "payment_type": _sb_text(pay_type) or CS_PAYMENT_TYPES[0],
        },
        "cost": {
            "base_price": base, "garden_area": _sb_num(row.get("garden_area")),
            "garden_price": garden_price, "floor_rise": floor_rise, "plc": plc,
            "apartment_consideration": total, "parking_total": parking_total,
            "total_consideration": total, "total_in_words": cs_words_inr(total),
        },
        "parking": parking,
        "payment": {"token": token, "booking": booking, "agreement": agreement, "total_demand": demand},
        "slabs": slabs,
    }


# ── the PDF: csp_render_pdf, APP.py:55463-55812, unchanged but for the logo path ──
def csp_render_pdf(sheet, path):
    """Draw the INVESTMENT SHEET at the exact coordinates measured off the
    master workbook's own PDF export (its text and vector positions, in
    points) — absolute placement, not a flowable-table approximation of it.
    Every x/y constant below came from inspecting that PDF's own content
    stream (pymupdf get_drawings()/get_text("dict")), so this places every
    fill and every piece of text exactly where the original does. Labels are
    the fixed template text; only the values change per flat, so hardcoding
    row positions here is safe — the row structure never varies.

    Availability is drawn as a small green/red icon (not a Unicode ✅/❌
    glyph): Helvetica has no colour-emoji support and a missing glyph prints
    as a black box on a customer-facing quotation.
    """
    from reportlab.lib import colors
    from reportlab.pdfgen import canvas as canvas_lib

    ORANGE = colors.HexColor("#FF9900")
    NAVY = colors.HexColor("#073763")
    TITLEBLUE = colors.HexColor("#1C4587")
    HDRGREY = colors.HexColor("#EFEFEF")
    RSGREY = colors.HexColor("#F3F3F3")
    TOTRS = colors.HexColor("#D9D9D9")
    GREEN = colors.HexColor("#D6E3BC")
    BLUELT = colors.HexColor("#CFE2F3")
    BLUEMD = colors.HexColor("#A4C2F4")
    BLUEBORDER = colors.HexColor("#1155CC")
    RULEGREY = colors.HexColor("#999999")
    DOTCOLOR = colors.HexColor("#434343")
    BLACK = colors.black

    flat, cost, pay = sheet["flat"], sheet["cost"], sheet["payment"]
    money = _csp_money

    PAGE_W, PAGE_H = 612, 936

    def CY(y_top):
        """measured top-down y -> canvas (bottom-up) y"""
        return PAGE_H - y_top

    c = canvas_lib.Canvas(path, pagesize=(PAGE_W, PAGE_H))
    c.setTitle(f"Investment Sheet — {flat.get('flat_id') or ''}")
    c.setAuthor("Alcove Realty")

    def txt(x, y_bottom, s, font="Helvetica-Bold", size=9.5, color=BLACK, align="left"):
        s = "" if s is None else str(s)
        if not s:
            return
        c.setFont(font, size)
        c.setFillColor(color)
        y = CY(y_bottom)
        if align == "right":
            c.drawRightString(x, y, s)
        elif align == "center":
            c.drawCentredString(x, y, s)
        else:
            c.drawString(x, y, s)

    def fillrect(x0, y0_top, x1, y1_top, color):
        c.saveState()
        c.setFillColor(color)
        c.rect(x0, CY(y1_top), x1 - x0, y1_top - y0_top, fill=1, stroke=0)
        c.restoreState()

    def strokerect(x0, y0_top, x1, y1_top, color=BLACK, width=0.7):
        c.saveState()
        c.setStrokeColor(color)
        c.setLineWidth(width)
        c.rect(x0, CY(y1_top), x1 - x0, y1_top - y0_top, fill=0, stroke=1)
        c.restoreState()

    def hline(x0, x1, y_top, color=BLACK, width=0.7):
        c.saveState()
        c.setStrokeColor(color)
        c.setLineWidth(width)
        c.line(x0, CY(y_top), x1, CY(y_top))
        c.restoreState()

    def vline(x, y0_top, y1_top, color=BLACK, width=0.7):
        c.saveState()
        c.setStrokeColor(color)
        c.setLineWidth(width)
        c.line(x, CY(y0_top), x, CY(y1_top))
        c.restoreState()

    def dotted(x0, x1, y_top, color=DOTCOLOR):
        if x1 <= x0:
            return
        c.saveState()
        c.setStrokeColor(color)
        c.setLineWidth(0.7)
        c.setDash(1.4, 1.4)
        c.line(x0, CY(y_top), x1, CY(y_top))
        c.restoreState()

    def dotted_rect(x0, y0_top, x1, y1_top, color=DOTCOLOR):
        c.saveState()
        c.setStrokeColor(color)
        c.setLineWidth(0.7)
        c.setDash(1.4, 1.4)
        c.rect(x0, CY(y1_top), x1 - x0, y1_top - y0_top, fill=0, stroke=1)
        c.restoreState()

    # ══════════════ border ══════════════
    c.saveState()
    c.setStrokeColor(ORANGE)
    c.setLineWidth(13.5)
    c.rect(30.3, 60.5, 550.6, 802.4, fill=0, stroke=1)
    c.restoreState()

    # ══════════════ logo ══════════════
    logo = os.path.join(_PORTAL_ROOT, "static", "images", "brand_strip_sangam.png")
    if os.path.exists(logo):
        c.drawImage(logo, 163.3, CY(159.0), width=290.3, height=77.0,
                    preserveAspectRatio=True, mask='auto')
    else:
        txt(306, 130, "ALCOVE REALTY · NEW KOLKATA SANGAM", "Helvetica-Bold", 13, NAVY, "center")

    # ══════════════ title bar ══════════════
    fillrect(161.2, 159.8, 450.0, 187.6, HDRGREY)
    hline(161.2, 450.0, 159.8, BLUEBORDER, 1.0)
    hline(161.2, 450.0, 187.6, BLUEBORDER, 1.0)
    txt(305.6, 179.5, "INVESTMENT SHEET", "Helvetica-Bold", 11, TITLEBLUE, "center")

    # ══════════════ timestamp ══════════════
    txt(571.97, 206.2, f"TIMESTAMP :{sheet.get('timestamp') or ''}", "Helvetica-Bold", 9.5, BLACK, "right")

    LABEL_X = 64.2
    VAL_R = 547.0
    DOT_L = 161.2   # value-column left edge, Apartment Details/Cost Details rows

    # ══════════════ Apartment Details ══════════════
    fillrect(36.4, 208.2, 161.9, 223.9, ORANGE)
    fillrect(161.2, 208.2, 186.9, 223.9, NAVY)
    # Baseline centered in the 15.7pt bar, same as the Total Consideration
    # Value bar below — not pinned near the bottom edge.
    txt(LABEL_X, 223.9 - 5.4, "Apartment Details", "Helvetica-Bold", 9.5, BLACK)

    details = [
        ("Apartment No.:", flat.get("flat_id"), 247.9, 251.4),
        ("Tower No.", flat.get("tower_label"), 267.1, 270.7),
        ("Flat Type.", flat.get("flat_type"), 286.4, 290.0),
        ("BHK Type:", flat.get("bhk_type"), 305.7, 309.2),
        ("Super Built Up Area :",
         (f"{money(flat.get('sba'))} Sq. Ft." if flat.get("sba") else ""), 324.9, 328.5),
    ]
    for label, value, y_text, y_dot in details:
        txt(LABEL_X, y_text, label, "Helvetica-Bold", 9.5, BLACK)
        dotted(DOT_L, 549.9, y_dot)
        txt(VAL_R, y_text, value, "Helvetica-Bold", 9.5, BLACK, "right")

    # ══════════════ Apartment Cost Details ══════════════
    fillrect(36.4, 344.5, 186.9, 360.2, ORANGE)
    fillrect(186.1, 344.5, 211.8, 360.2, NAVY)
    txt(LABEL_X, 360.2 - 5.4, "Apartment Cost Details", "Helvetica-Bold", 9.5, BLACK)

    RS_X = 460.4
    fillrect(449.3, 365.9, 475.0, 443.6, RSGREY)   # Rs. column bg, all 4 rows
    fillrect(474.3, 365.9, 549.9, 385.8, ORANGE)   # Base Price headline highlight

    txt(LABEL_X, 381.4, "Base Price :", "Helvetica-Bold", 9.5, BLACK)
    dotted(DOT_L, 472.8, 385.0)
    txt(RS_X, 381.4, "Rs.", "Helvetica-Bold", 9.5, BLACK)
    txt(VAL_R, 381.4, money(cost.get("base_price")), "Helvetica-Bold", 9.5, BLACK, "right")

    ga = cost.get("garden_area")
    txt(LABEL_X, 400.7, "Garden :", "Helvetica-Bold", 9.5, BLACK)
    dotted(DOT_L, 355.0, 404.3)
    # Garden Area is its own dotted-bordered input cell in the master
    # workbook (distinct from the plain underline the other rows use), so
    # the "Sq. Ft." unit reads as a fixed label outside a fillable box
    # rather than just more dotted line. Widened to 44pt and right-anchored
    # near the box's own right edge (not the box's left edge) so a real
    # value like "1004" sits inside the box instead of overflowing it.
    dotted_rect(355.0, 392.0, 399.0, 404.3)
    txt(396.0, 400.7, money(ga) if ga else "-", "Helvetica-Bold", 9.5, BLACK, "right")
    txt(402.2, 400.7, "Sq. Ft.", "Helvetica-Bold", 9.5, BLACK)
    dotted(430.0, 549.9, 404.3)
    txt(RS_X, 400.7, "Rs.", "Helvetica-Bold", 9.5, BLACK)
    txt(VAL_R, 400.7, money(cost.get("garden_price")), "Helvetica-Bold", 9.5, BLACK, "right")

    txt(LABEL_X, 419.9, "Floor Rise :", "Helvetica-Bold", 9.5, BLACK)
    dotted(DOT_L, 549.9, 423.5)
    txt(RS_X, 419.9, "Rs.", "Helvetica-Bold", 9.5, BLACK)
    txt(VAL_R, 419.9, money(cost.get("floor_rise")), "Helvetica-Bold", 9.5, BLACK, "right")

    txt(LABEL_X, 439.2, "PLC :", "Helvetica-Bold", 9.5, BLACK)
    dotted(DOT_L, 549.9, 442.8)
    txt(RS_X, 439.2, "Rs.", "Helvetica-Bold", 9.5, BLACK)
    txt(VAL_R, 439.2, money(cost.get("plc")), "Helvetica-Bold", 9.5, BLACK, "right")

    # ══════════════ Parking table ══════════════
    PK_L, PK_R = 61.3, 549.9
    NAME_R, NOS_R, RATE_R = 186.5, 236.4, 374.8
    RS_L2, AMT_L = 449.3, 475.0

    hdr_top, hdr_bot = 461.4, 481.4
    fillrect(PK_L, hdr_top, PK_R, hdr_bot, HDRGREY)
    txt((PK_L + NAME_R) / 2, hdr_bot - 11, "PARKING AVAILABILITY", "Helvetica-Bold", 8, BLACK, "center")
    txt((NAME_R + NOS_R) / 2, hdr_bot - 11, "NOS.", "Helvetica-Bold", 8, BLACK, "center")
    txt((NOS_R + RATE_R) / 2, hdr_bot - 11, "RATE [Rs.]", "Helvetica-Bold", 8, BLACK, "center")
    txt((RATE_R + PK_R) / 2, hdr_bot - 11, "TOTAL AMOUNT", "Helvetica-Bold", 8, BLACK, "center")

    ROW_H = 22.8
    row_bounds = []
    y = hdr_bot
    for _ in range(4):
        row_bounds.append((y, y + ROW_H))
        y += ROW_H
    cons_top, cons_bot = y, y + 21.4
    words_top, words_bot = cons_bot, cons_bot + 19.3

    # RSGREY/verticals start below the header row, not through it — "TOTAL
    # AMOUNT" is a merged header spanning both the Rs. and amount columns.
    fillrect(RS_L2, hdr_bot, AMT_L, words_bot, RSGREY)
    hline(PK_L, PK_R, hdr_bot, BLACK, 0.7)
    # Between the 4 parking rows themselves the divider is dotted, like the
    # cost-details rows above — only the line separating the last parking
    # row from the solid Apartment Consideration bar is a plain rule.
    for i, (r_top, r_bot) in enumerate(row_bounds):
        if i < len(row_bounds) - 1:
            dotted(PK_L, PK_R, r_bot)
        else:
            # The rule above Apartment Consideration's green cell is drawn
            # in the same green (so it reads as part of that cell's own
            # border, not a plain divider) while the rule above its blue
            # cell stays a normal black rule.
            hline(PK_L, 375.1, r_bot, GREEN, 0.7)
            hline(375.1, PK_R, r_bot, BLACK, 0.7)
    for x in (NAME_R, NOS_R, RATE_R):
        vline(x, hdr_top, cons_top, BLACK, 0.6)
    vline(RS_L2, hdr_bot, words_top, BLACK, 0.6)
    vline(AMT_L, hdr_bot, words_top, BLACK, 0.6)
    hline(PK_L, PK_R, cons_bot, BLACK, 0.7)

    PARK_KEYS = ("exclusive", "independent", "dependent", "two_wheeler")
    for (r_top, r_bot), key in zip(row_bounds, PARK_KEYS):
        p = sheet["parking"].get(key) or {}
        name = p.get("label") or CSP_PARKING_LABELS.get(key, key)
        qty = p.get("nos") or 0
        y_text = r_bot - 8.6
        txt(LABEL_X, y_text, name, "Helvetica-Bold", 8.5, BLACK)
        txt((NAME_R + NOS_R) / 2, y_text, str(qty), "Helvetica", 8.5, BLACK, "center")
        # Rate is the per-unit price for this parking type regardless of
        # whether it was picked — only show it on the row actually taken
        # (qty > 0); every other row reads 0, same as its Total Amount.
        txt(RATE_R - 8, y_text, money(p.get("rate")) if qty else money(0),
            "Helvetica", 8.5, BLACK, "right")
        txt(RS_X, y_text, "Rs.", "Helvetica-Bold", 8.5, BLACK)
        txt(VAL_R, y_text, money(p.get("amount")), "Helvetica", 8.5, BLACK, "right")

    # Apartment Consideration
    fillrect(PK_L, cons_top, 375.1, cons_bot, GREEN)
    fillrect(374.4, cons_top, 450.0, cons_bot, BLUELT)
    fillrect(449.3, cons_top, 475.0, cons_bot, BLUEMD)
    fillrect(474.3, cons_top, PK_R, cons_bot, BLUELT)
    vline(375.1, cons_top, cons_bot, BLACK, 0.7)
    y_text = cons_bot - 8.3
    txt(372.3, y_text, "Apartment Consideration", "Helvetica-Bold", 8.5, BLACK, "right")
    txt(RS_X, y_text, "Rs.", "Helvetica-Bold", 8.5, BLACK)
    txt(VAL_R, y_text, money(cost.get("apartment_consideration")), "Helvetica-Bold", 8.5, BLACK, "right")

    # InWords
    txt(LABEL_X, words_bot - 8.3, f"InWords : {cost.get('total_in_words') or ''}",
        "Helvetica-Bold", 8.5, BLACK)

    # Outer box border drawn last, after every fill in this table — a fill
    # whose edge lands exactly on the border (e.g. Apartment Consideration's
    # BLUELT cell reaching PK_R) paints right over a border drawn earlier,
    # erasing most of that line.
    strokerect(PK_L, hdr_top, PK_R, words_bot, BLACK, 0.7)

    # ══════════════ Total Consideration Value ══════════════
    tcv_top, tcv_bot = words_bot + 8.3, words_bot + 8.3 + 15.7
    fillrect(36.4, tcv_top, 350.2, tcv_bot, ORANGE)
    fillrect(349.5, tcv_top, 375.1, tcv_bot, NAVY)
    fillrect(374.4, tcv_top, 450.0, tcv_bot, RSGREY)
    fillrect(449.3, tcv_top, 475.0, tcv_bot, TOTRS)
    fillrect(474.3, tcv_top, 549.9, tcv_bot, RSGREY)
    strokerect(374.8, tcv_top, 549.9, tcv_bot, BLUEBORDER, 0.7)
    # Baseline centered in the 15.7pt bar (Helvetica-Bold ascent/descent at
    # 9.5pt ≈ 6.8/2.0pt), not pinned near either edge.
    y_text = tcv_bot - 5.4
    txt(LABEL_X, y_text, "Total Consideration Value", "Helvetica-Bold", 9.5, BLACK)
    txt(RS_X, y_text, "Rs.", "Helvetica-Bold", 9.5, BLACK)
    txt(VAL_R, y_text, money(cost.get("total_consideration")), "Helvetica-Bold", 9.5, BLACK, "right")

    # ══════════════ Construction Status box ══════════════
    box_top = 650.8
    cs_top, cs_bot = box_top, 682.9
    tok_top, tok_bot = cs_bot, 705.0
    bkg_top, bkg_bot = tok_bot, 727.1
    agr_top, agr_bot = bkg_bot, 753.5
    td_top, td_bot = agr_bot, 774.5
    box_bot = td_bot
    CS_DOT_L, CS_DOT_R = 349.5, 547.7

    fillrect(RS_L2, tok_top, AMT_L, agr_bot, RSGREY)
    dotted(CS_DOT_L, CS_DOT_R, cs_bot)
    dotted(CS_DOT_L, CS_DOT_R, tok_bot)
    dotted(CS_DOT_L, CS_DOT_R, bkg_bot)

    txt(LABEL_X, cs_bot - 10, "Construction Status of Specific Building", "Helvetica-Bold", 8.5, BLACK)
    txt(VAL_R, cs_bot - 15.7, flat.get("construction_label") or "", "Helvetica", 8.5, BLACK, "right")

    txt(LABEL_X, tok_bot - 8.3, "Initial Token Amount", "Helvetica", 8.5, BLACK)
    txt(RS_X, tok_bot - 8.3, "Rs.", "Helvetica-Bold", 8.5, BLACK)
    txt(VAL_R, tok_bot - 8.3, money(pay.get("token")), "Helvetica", 8.5, BLACK, "right")

    txt(LABEL_X, bkg_bot - 8.3, "Booking Amount  (within 7 Days from Token Payment)",
        "Helvetica", 8.5, BLACK)
    txt(RS_X, bkg_bot - 8.3, "Rs.", "Helvetica-Bold", 8.5, BLACK)
    txt(VAL_R, bkg_bot - 8.3, money(pay.get("booking")), "Helvetica", 8.5, BLACK, "right")

    txt(LABEL_X, agr_bot - 18.6, "Agreement Payment (Construction Linked)", "Helvetica", 8.5, BLACK)
    txt(LABEL_X, agr_bot - 7.4, "(within 15 Days from Token)", "Helvetica", 8.5, BLACK)
    txt(RS_X, agr_bot - 12, "Rs.", "Helvetica-Bold", 8.5, BLACK)
    txt(VAL_R, agr_bot - 12, money(pay.get("agreement")), "Helvetica", 8.5, BLACK, "right")

    fillrect(PK_L, td_top, 375.1, td_bot, GREEN)
    fillrect(374.4, td_top, 450.0, td_bot, BLUELT)
    fillrect(449.3, td_top, 475.0, td_bot, BLUEMD)
    fillrect(474.3, td_top, PK_R, td_bot, BLUELT)
    vline(375.1, td_top, td_bot, BLACK, 0.7)
    hline(PK_L, PK_R, td_top, BLACK, 0.7)
    y_text = td_bot - 8.3
    txt(372.3, y_text, "Total Demand Payable as on date*", "Helvetica-Bold", 9, BLACK, "right")
    txt(RS_X, y_text, "Rs.", "Helvetica-Bold", 9, BLACK)
    txt(VAL_R, y_text, money(pay.get("total_demand")), "Helvetica-Bold", 9, BLACK, "right")

    # Outer box border drawn last, after every fill in this box — same
    # reason as the parking table above: Total Demand's BLUELT cell reaches
    # PK_R and would otherwise paint over a border already drawn there.
    strokerect(PK_L, box_top, PK_R, box_bot, BLACK, 0.7)

    # ══════════════ footnotes ══════════════
    rule_y = box_bot + 13.5
    hline(36.4, 574.8, rule_y, RULEGREY, 2.2)
    fy = rule_y + 14
    for line in ("* G.S.T. applicable as per actual",
                 "** Legal Charges Twelve Thousand, Registration Cost, Stamp Duty "
                 "& Incidental Charges Extra.",
                 "*** This Cost Sheet is Valid Only Today. Prices and Availability "
                 "are subject to change."):
        txt(LABEL_X, fy, line, "Helvetica-Bold", 7.2, BLACK)
        fy += 11

    c.showPage()
    c.save()
    return path


def render_pdf_bytes(sheet):
    buf = io.BytesIO()
    csp_render_pdf(sheet, buf)
    return buf.getvalue()


def _pdf_name(sheet):
    # the name the portal gives the WhatsApp document (APP.py:55994)
    return f"Cost_Sheet_{(sheet['flat'].get('flat_id') or 'Sangam').replace(' ', '_')}.pdf"


# ── tools ───────────────────────────────────────────────────────────────────
_PARKING_PROPS = {k: {"type": "integer", "minimum": 0, "maximum": CSP_MAX_PARKING,
                      "description": f"{CSP_PARKING_LABELS[k]} count (0-3)"} for k in CSP_PARKING_ORDER}

TOOLS = [
    {"name": "quote_units", "who": lambda s: bool(s.all_access or can_cost_sheet(s)),
     "description": "Sangam towers (with category) or, for one tower, the units a cost sheet can be "
                    "quoted for (unsold, not on hold), as the portal's /quote form offers them. Use "
                    "before quote_cost_sheet when the asker is unsure of the unit.",
     "input_schema": {"type": "object", "properties": {
         "tower": {"type": "string", "description": "Tower number, e.g. 5 or T5. Omit for the tower list."}},
         "additionalProperties": False}},
    {"name": "quote_cost_sheet", "who": lambda s: bool(s.all_access or can_cost_sheet(s)),
     "description": "Cost sheet / Investment Sheet for one Sangam unit with the chosen parking: base "
                    "price, garden, floor rise, PLC, parking, total consideration, token / booking / "
                    "agreement amounts and total demand, same figures as the portal's /cost_sheet. "
                    "Sends the PDF to the asker unless pdf=false.",
     "input_schema": {"type": "object", "properties": {
         "tower": {"type": "string", "description": "Tower number, e.g. 4 or T4"},
         "unit": {"type": "string", "description": "Floor + stack, e.g. 24B"},
         **_PARKING_PROPS,
         "pay_type": {"type": "string", "enum": CS_PAYMENT_TYPES},
         "pdf": {"type": "boolean", "description": "Send the PDF (default true)"}},
         "required": ["tower", "unit"], "additionalProperties": False}},
    {"name": "prepare_quote_log", "who": can_cost_sheet,
     "description": "Record a quote given to a customer in the portal's cost-sheet request log, as "
                    "/quote/submit does: needs the Salesforce Lead ID (L-DD / MM / YYYY-serial), the "
                    "customer's WhatsApp number, tower, unit and parking. Asker must reply YES. The "
                    "bot never messages the customer; the asker forwards the PDF.",
     "input_schema": {"type": "object", "properties": {
         "sf_lead_id": {"type": "string"}, "mobile": {"type": "string"},
         "tower": {"type": "string"}, "unit": {"type": "string"}, **_PARKING_PROPS},
         "required": ["sf_lead_id", "mobile", "tower", "unit"], "additionalProperties": False}},
]


def _view(sheet):
    f, c, p = sheet["flat"], sheet["cost"], sheet["payment"]
    return {
        "flat_id": f["flat_id"], "tower": f["tower_label"], "category": f["category"],
        "bhk": f["bhk_type"], "super_built_up_sqft": f["sba"], "status": f["status"],
        "scheme": f["scheme"], "construction_status": f["construction_label"],
        "payment_type": f["payment_type"],
        "base_price": c["base_price"], "garden_area_sqft": c["garden_area"],
        "garden_price": c["garden_price"], "floor_rise": c["floor_rise"], "plc": c["plc"],
        "parking": [{"type": v["label"], "nos": v["nos"], "rate": v["rate"], "amount": v["amount"],
                     "tower_stock_available": v["available"]} for v in sheet["parking"].values()],
        "parking_total": c["parking_total"],
        "total_consideration": c["total_consideration"], "in_words": c["total_in_words"],
        "initial_token": p["token"], "booking_amount": p["booking"],
        "agreement_payment": p["agreement"], "total_demand_as_on_date": p["total_demand"],
        "notes": "GST as per actual; legal charges Rs 12,000, registration, stamp duty and "
                 "incidentals extra; valid only today.",
    }


def run(scope, phone, name, args, state):
    if not (can_cost_sheet(scope) or (scope.all_access and not name.startswith("prepare_"))):
        raise tasks.ScopeError("The cost sheet is open only to the Sales Booking team.")
    if name == "quote_units":
        if not args.get("tower"):
            return {"towers": [{"tower": f"T{t}", "category": SB_CATEGORY_BY_BLDG.get(int(t), "")}
                               for t in TOWERS]}
        t = _tower(args["tower"])
        flats, held = cs_flats(t), held_flats()
        units = [(f.get("flat_id") or "").split(" ", 1)[-1] for f in flats if quotable(f, held)]
        return {"tower": f"T{t}", "category": SB_CATEGORY_BY_BLDG.get(int(t), ""),
                "units_in_tower": len(flats), "quotable_units": units, "quotable_count": len(units)}

    if name == "quote_cost_sheet":
        fid = _flat_id(args.get("tower"), args.get("unit"))
        nos = csp_collect_nos(lambda k: args.get(k))
        sheet = cs_build_sheet(fid, nos, args.get("pay_type"))
        out = _view(sheet)
        held = fid in held_flats()
        if held:
            out["on_hold"] = True
        if args.get("pdf", True):
            state.setdefault("files", []).append((render_pdf_bytes(sheet), _pdf_name(sheet), "application/pdf"))
            out["pdf"] = f"{_pdf_name(sheet)} attached"
        return out

    if name == "prepare_quote_log":
        lead = csp_clean_lead_id(args.get("sf_lead_id"))
        if not lead:
            raise tasks.ScopeError("Give a valid Salesforce Lead ID, like L-02 / 11 / 2026-450783.")
        mobile = csp_clean_mobile(args.get("mobile"))
        if not mobile:
            raise tasks.ScopeError("Give the customer's valid WhatsApp number.")
        fid = _flat_id(args.get("tower"), args.get("unit"))
        nos = csp_collect_nos(lambda k: args.get(k))
        flat = next((f for f in cs_flats(fid.split(" ")[0][1:]) if f.get("flat_id") == fid), None)
        if not flat or not quotable(flat, held_flats()):
            raise tasks.ScopeError(f"{fid} is sold, on hold or not open for sale, so the portal's "
                                   f"quote form does not offer it.")
        sheet = cs_build_sheet(fid, nos)
        f = sheet["flat"]
        params = {"sf_lead_id": lead, "mobile": mobile, "flat_id": fid, "nos": nos,
                  "category": f["category"], "tower": str(f["tower_no"] or ""),
                  "unit": fid.split(" ", 1)[-1],
                  "total": sheet["cost"]["total_consideration"], "codes": sorted(_codes(scope))}
        state.setdefault("files", []).append((render_pdf_bytes(sheet), _pdf_name(sheet), "application/pdf"))
        park = ", ".join(f"{CSP_PARKING_LABELS[k]} x{v}" for k, v in nos.items() if v) or "none"
        summary = (f"Log a cost-sheet quote (as the portal's /quote does)\n"
                   f"• Lead: {lead}\n• Customer WhatsApp: {mobile}\n• Unit: {fid} ({f['bhk_type'] or ''})\n"
                   f"• Parking: {park}\n• Total consideration: Rs. {_csp_money(params['total'])}\n"
                   f"The PDF is attached for you to forward; the bot will not message the customer.")
        return features.propose(phone, NAME, "log", params, summary, scope.me["emp_code"])

    raise tasks.ScopeError("Unknown tool.")


# ── the confirmed write: csp_log_request + csp_set_wa_status (APP.py:55940-55979) ──
def _log(params, actor, phone):
    import writes
    codes = {str(actor).upper(), *[str(c).upper() for c in params.get("codes") or []]}
    if not codes & SB_MENU_ALLOWED_EMP_CODES:
        raise writes.WriteError("the cost sheet is open only to the Sales Booking team.")
    fid = params["flat_id"]
    if not _FLAT_RE.match(fid or ""):
        raise writes.WriteError("bad unit.")
    nos = {k: max(0, min(CSP_MAX_PARKING, int(params["nos"].get(k) or 0))) for k in CSP_PARKING_ORDER}
    token = uuid.uuid4().hex
    with writes.tx() as cur:
        # state re-check inside the transaction: still offered by the public form
        cur.execute(f"SELECT status FROM {DB}.raw_sheet WHERE project_id = %s AND flat_id = %s",
                    (PROJECT_ID, fid))
        row = cur.fetchone()
        cur.execute(f"SELECT flat_id FROM {DB}.unit_hold WHERE is_active = 1 AND flat_id = %s", (fid,))
        held = cur.fetchone()
        if not row or held or (row.get("status") or "").strip().lower() in ("sold", "booked", "not open for sale"):
            raise writes.WriteError(f"{fid} is no longer available (sold, on hold or not open for sale).")
        cols = ["token", "mobile", "category", "tower", "unit", "flat_id",
                "nos_independent", "nos_dependent", "nos_exclusive", "nos_two_wheeler",
                "total_consideration", "pdf_file", "source", "ip", "user_agent", "sf_lead_id"]
        # pdf_file NULL: the PDF lives in the chat, not in the portal's static/cost_sheets
        vals = [token, params["mobile"], params.get("category"), params.get("tower"), params.get("unit"), fid,
                nos["independent"], nos["dependent"], nos["exclusive"], nos["two_wheeler"],
                params.get("total"), None, "whatsapp-bot", None, f"Executive Assistant bot ({actor})",
                params["sf_lead_id"]]
        cur.execute(f"INSERT INTO {DB}.cost_sheet_request "
                    f"(created_at, wa_status, {', '.join(cols)}) "
                    f"VALUES (NOW(), 'pending', {', '.join(['%s'] * len(vals))})", vals)
        cur.execute(f"UPDATE {DB}.cost_sheet_request SET wa_status = %s, wa_detail = %s WHERE token = %s",
                    ("not_sent", f"PDF given to {actor} on the Executive Assistant bot; "
                                 f"not sent to the customer by the bot", token))
    return (f"Quote for {fid} logged against {params['sf_lead_id']} (Rs. {_csp_money(params.get('total'))}). "
            f"Please forward the PDF to the customer yourself.")


ACTIONS = {"log": _log}
JOBS = []
