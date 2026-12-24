"""
HighRise (legacy ERP, SQL Server) store stock, read through the MCP server's
highrise_query tool -- the only path the bot has to HighRise: the server's
highrise_db.py (alcove_mcp_server/highrise_db.py) connects to the SQL VM
(10.10.0.12) with its own read-only login, and the bot has no SQL Server driver
or login of its own (db_direct is MySQL only). assistant.py's full-access
highrise_query tool goes the same way (assistant.py _FULL_MCP).

Owner, 11-Dec-2026: site store stock is kept in HighRise; "HighRise, all
access" -- every active employee may ask about stock quantities, dates and open
POs. Prices / rates only for the full-access list; vendor contact and bank
details never (scrub() below, on top of selecting named columns only).

HR_MAP says which HighRise tables and columns hold what. It is None until the
tables have been read with highrise_search_objects / highrise_describe_table
(the VM was down on 11-Dec while this was written): with HR_MAP None every
call raises HighRiseUnavailable("not mapped"), so nothing is guessed. Shape:

HR_MAP = {
  "db": "HighrisePurchase",                      # database for every section
  "items":    {"table": "dbo.X", "id": "...", "name": "...", "code": "...", "unit": "...",
               "where": "<constant filter, optional>"},
  "stock":    {"table": "...", "item": "...", "store": "...", "project": "...(optional)", "qty": "...",
               "where": "..."},                # closing stock / signed ledger: SUM(qty) per store
  "receipts": {"table": "...", "item": "...", "store": "...", "date": "...", "where": "..."},
  "issues":   {"table": "...", "item": "...", "store": "...", "date": "...", "where": "..."},
  "orders":   {"table": "...", "item": "...", "store": "...", "no": "...", "qty": "...",
               "received": "...(optional)", "due": "...(optional)", "rate": "...(optional)",
               "where": "<open-PO condition>"},
  "indents":  {"table": "...", "item": "...", "store": "...", "no": "...", "qty": "...",
               "required_by": "...(optional)", "where": "<open-indent condition>"},
  "reorder":  {"table": "...", "item": "...", "store": "...", "level": "...", "where": "..."},
}
Every section except items is optional. "where" strings are code constants,
never user text. Identifiers are checked and bracketed; user text only ever
reaches SQL as an escaped N'...' literal.
"""

import difflib
import re

# Filled 22-Dec-2026 from the live HighRise (SQL Server 2017, 16.112.169.160):
# HighrisePurchase holds Stock / Store / GRN / Issue / PO_* / Requisition; the
# material (Material_Lib: Stock / GRN numbers match it, Material_Master is an
# older partial list), unit and project masters are in HighriseEngineering. HighRise keys
# stores and projects by id, so each section is a fixed derived table ("sql",
# a code constant, never user text) that carries the names. Deleted GRN / Issue
# rows have a real Delete_Date (live rows: NULL or 1900-01-01). PO_Status 0 =
# Approve (open; 3 Completed, 2 Cancelled, 4 Foreclosed, 5 UnApproved).
# Requisition ReqStatus_Id 0 Pending / 1 Approved / 2 Qty Approved; open = no PO
# yet, raised in the last 180 days. HighRise keeps no reorder levels.
_ENG = "HighriseEngineering.dbo"
_LIVE = "(x.Delete_Date IS NULL OR x.Delete_Date < '1900-01-02')"
HR_MAP = {
    "db": "HighrisePurchase",
    "items": {"sql": f"""SELECT m.Material_no AS id, RTRIM(m.Material_Name) AS name,
                                CAST(m.Material_no AS varchar(12)) AS code, RTRIM(u.Unit_Name) AS unit
                           FROM {_ENG}.Material_Lib m LEFT JOIN {_ENG}.Unit_Master u ON u.Unit_No = m.Unit_Technical
                          WHERE m.Lib_childpresent = 0 AND m.Material_Name NOT LIKE '(Not to Use)%'""",
              "id": "id", "name": "name", "code": "code", "unit": "unit"},
    "stock": {"sql": f"""SELECT s.MatNo AS item, RTRIM(st.StoreName) AS store, RTRIM(p.ProjNm) AS project, s.GoodQty AS qty
                           FROM dbo.Stock s JOIN dbo.Store st ON st.StoreId = s.StoreNo
                           LEFT JOIN {_ENG}.Project p ON p.ProjNo = st.Project_Id""",
              "item": "item", "store": "store", "project": "project", "qty": "qty"},
    "receipts": {"sql": f"""SELECT x.Mat_No AS item, RTRIM(st.StoreName) AS store, RTRIM(p.ProjNm) AS project, x.GRN_Date AS d
                              FROM dbo.GRN x JOIN dbo.Store st ON st.StoreId = x.Receiving_Store
                              LEFT JOIN {_ENG}.Project p ON p.ProjNo = st.Project_Id WHERE {_LIVE}""",
                 "item": "item", "store": "store", "project": "project", "date": "d"},
    "issues": {"sql": f"""SELECT x.Mat_No AS item, RTRIM(st.StoreName) AS store, RTRIM(p.ProjNm) AS project, x.Issue_Date AS d
                            FROM dbo.Issue x JOIN dbo.Store st ON st.StoreId = x.Issuing_Store
                            LEFT JOIN {_ENG}.Project p ON p.ProjNo = st.Project_Id""",
               "item": "item", "store": "store", "project": "project", "date": "d"},
    "orders": {"sql": f"""SELECT d.Material_No AS item, RTRIM(p.ProjNm) AS store, RTRIM(p.ProjNm) AS project,
                                 h.PO_No AS no, d.Qty AS qty,
                                 ISNULL((SELECT SUM(x.Good_Qty) FROM dbo.GRN x
                                          WHERE x.PODetail_id = d.PODetail_Id AND {_LIVE}), 0) AS received,
                                 h.ValidTill_Date AS due, d.Net_Rate AS rate
                            FROM dbo.PO_Detail d JOIN dbo.PO_Header h ON h.PO_No = d.PO_No
                            LEFT JOIN {_ENG}.Project p ON p.ProjNo = h.Project_Id
                           WHERE h.PO_Status = 0""",
               "item": "item", "store": "store", "project": "project", "no": "no", "qty": "qty",
               "received": "received", "due": "due", "rate": "rate", "where": "[qty] > [received]"},
    "indents": {"sql": f"""SELECT r.Material_Id AS item, RTRIM(p.ProjNm) AS store, RTRIM(p.ProjNm) AS project,
                                  r.Requisition_Id AS no, COALESCE(NULLIF(r.Approved_Qty, 0), r.Qty) AS qty,
                                  r.Requirement_Date AS required_by
                             FROM dbo.Requisition r LEFT JOIN {_ENG}.Project p ON p.ProjNo = r.Project_Id
                            WHERE r.ReqStatus_Id IN (0, 1, 2) AND ISNULL(r.PODetail_Id, 0) = 0
                              AND r.Requisition_Date >= DATEADD(day, -180, GETDATE())""",
                "item": "item", "store": "store", "project": "project", "no": "no", "qty": "qty",
                "required_by": "required_by"},
}

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_ ]{0,127}$")
_PRICE = re.compile(r"rate|price|amount|value|cost|basic|total", re.I)
_PRIVATE = re.compile(r"phone|mobile|email|e_mail|bank|ifsc|account|acct|pan|gstin|address|contact", re.I)


class HighRiseUnavailable(Exception):
    pass


def mapped():
    return bool(HR_MAP and HR_MAP.get("db") and HR_MAP.get("items"))


def ident(name):
    parts = str(name or "").split(".")
    if not parts or len(parts) > 3 or not all(_IDENT.match(p) for p in parts):
        raise ValueError(f"bad HighRise identifier {name!r}")
    return ".".join(f"[{p}]" for p in parts)


def _clean(text):
    s = re.sub(r"[^A-Za-z0-9 ./&()_-]", " ", str(text or ""))
    return re.sub(r"-{2,}", "-", s).strip()[:80]


def lit(text):
    """N'...' literal of cleaned user text (letters, digits, a few marks)."""
    return "N'" + _clean(text).replace("'", "''") + "'"


def like(text):
    """N'%w1%w2%' or '' (the % are added after cleaning)."""
    words = _clean(str(text or "").replace("%", " ").replace("_", " ")).split()
    return ("N'%" + "%".join(words) + "%'") if words else ""


def scrub(row, full_access):
    out = {}
    for k, v in row.items():
        if _PRIVATE.search(k) and not full_access:      # full access sees everything (owner, 24-Dec-2026)
            continue
        if _PRICE.search(k) and not full_access:
            continue
        out[k] = v
    return out


def hr_q(sql, limit=200):
    if not mapped():
        raise HighRiseUnavailable("HighRise store tables are not mapped yet")
    import highrise_direct
    try:
        out = highrise_direct.call("highrise_query", {"sql": " ".join(sql.split()), "database": HR_MAP["db"],
                                                       "limit": int(limit), "format": "json"})
    except Exception as exc:  # noqa: BLE001 - VM off, not configured, denied, rate limit
        msg = str(exc)
        if "not reachable" in msg:
            raise HighRiseUnavailable("the HighRise server is down or not reachable just now") from exc
        raise HighRiseUnavailable("HighRise could not be read just now") from exc
    if not isinstance(out, dict):
        raise HighRiseUnavailable("unexpected reply from HighRise")
    rows, cols = out.get("rows") or [], out.get("columns") or []
    if rows and isinstance(rows[0], list):
        rows = [dict(zip(cols, r)) for r in rows]
    return rows


def _sec(name):
    s = (HR_MAP or {}).get(name)
    return s if s and (s.get("table") or s.get("sql")) else None


def _from(sec):
    """A mapped table, or the section's fixed derived table (code constant)."""
    return f"({' '.join(sec['sql'].split())}) AS s" if sec.get("sql") else ident(sec["table"])


def _where(sec, *extra):
    conds = [c for c in (sec.get("where"), *extra) if c]
    return (" WHERE " + " AND ".join(f"({c})" for c in conds)) if conds else ""


def _in(ids):
    return ",".join(lit(i) for i in ids) or "N''"


def match_items(material, n=5):
    sec = HR_MAP["items"]
    words = [w for w in re.sub(r"[^A-Za-z0-9 ]", " ", str(material or "")).lower().split() if len(w) >= 2]
    if not words:
        return [], 0
    cols = (f"{ident(sec['id'])} AS id, {ident(sec['name'])} AS name"
            + (f", {ident(sec['code'])} AS code" if sec.get("code") else "")
            + (f", {ident(sec['unit'])} AS unit" if sec.get("unit") else ""))
    name = ident(sec["name"])
    code = ident(sec["code"]) if sec.get("code") else None
    lk = like(material)
    cond = f"{name} LIKE {lk}" + (f" OR {code} LIKE {lk}" if code else "")
    rows = hr_q(f"SELECT TOP 60 {cols} FROM {_from(sec)}{_where(sec, cond)} ORDER BY {name}", 60)
    if not rows:
        ors = " OR ".join(f"{name} LIKE {like(w)}" for w in words if len(w) >= 3)
        if ors:
            rows = hr_q(f"SELECT TOP 200 {cols} FROM {_from(sec)}{_where(sec, ors)} ORDER BY {name}", 200)
    want = " ".join(words)

    def score(r):
        nm = str(r.get("name") or "").lower()
        return (sum(1 for w in words if w in nm or w in str(r.get("code") or "").lower()),
                difflib.SequenceMatcher(None, want, nm).ratio())

    ranked = sorted(rows, key=score, reverse=True)
    if ranked and score(ranked[0])[0] == 0 and score(ranked[0])[1] < 0.5:
        ranked = []
    return ranked[:n], len(rows)


def _store_cond(sec, place):
    lk = like(place)
    if not lk:
        return None
    cols = [ident(sec["store"])] + ([ident(sec["project"])] if sec.get("project") else [])
    return " OR ".join(f"{c} LIKE {lk}" for c in cols)


def _grouped(secname, ids, place, agg_sql, alias):
    sec = _sec(secname)
    if not sec:
        return None
    store = ident(sec["store"])
    item = ident(sec["item"])
    cond = item + " IN (" + _in(ids) + ")"
    rows = hr_q(f"SELECT TOP 500 {item} AS item, {store} AS store, {agg_sql(sec)} AS {alias} "
                f"FROM {_from(sec)}{_where(sec, cond, _store_cond(sec, place))} "
                f"GROUP BY {item}, {store} ORDER BY {store}", 500)
    return {(str(r.get("item")), str(r.get("store") or "").strip()): r.get(alias) for r in rows}


def _lines(secname, ids, place, fields, top=50):
    sec = _sec(secname)
    if not sec:
        return None
    item = ident(sec["item"])
    cols = [f"{item} AS item", f"{ident(sec['store'])} AS store"] + \
        [f"{ident(sec[f])} AS {f}" for f in fields if sec.get(f)]
    order = ident(sec["due"]) if sec.get("due") else ident(sec.get("required_by") or sec["no"])
    cond = item + " IN (" + _in(ids) + ")"
    return hr_q(f"SELECT TOP {int(top)} {', '.join(cols)} FROM {_from(sec)}"
                f"{_where(sec, cond, _store_cond(sec, place))} ORDER BY {order}", top)


def stock_for(material, place, full_access, fmt, num):
    """{'items': [...]} from HighRise, or {'no_match': ...}. Raises HighRiseUnavailable."""
    if not mapped():
        raise HighRiseUnavailable("HighRise store tables are not mapped yet")
    items, found = match_items(material)
    if not items:
        return {"no_match": f"No material in the HighRise item master matches '{str(material)[:60]}'."}
    ids = [str(i["id"]) for i in items]
    on_hand = _grouped("stock", ids, place, lambda s: f"SUM({ident(s['qty'])})", "qty") or {}
    last_in = _grouped("receipts", ids, place, lambda s: f"MAX({ident(s['date'])})", "d") or {}
    last_out = _grouped("issues", ids, place, lambda s: f"MAX({ident(s['date'])})", "d") or {}
    level = _grouped("reorder", ids, place, lambda s: f"MAX({ident(s['level'])})", "lvl") or {}
    orders = _lines("orders", ids, place, ("no", "qty", "received", "due", "rate")) or []
    indents = _lines("indents", ids, place, ("no", "qty", "required_by")) or []
    out = []
    for it in items:
        iid = str(it["id"])
        stores = {}
        for src in (on_hand, last_in, last_out, level):
            for (i, st) in src:
                if i == iid:
                    stores.setdefault(st, {"store": st})
        for st, s in stores.items():
            k = (iid, st)
            if k in on_hand:
                s["on_hand"] = num(on_hand[k])
            if last_in.get(k):
                s["last_receipt"] = fmt(last_in[k])
            if last_out.get(k):
                s["last_issue"] = fmt(last_out[k])
            if level.get(k) not in (None, ""):
                s["reorder_level"] = num(level[k])
                s["below_reorder"] = num(on_hand.get(k)) <= num(level[k])
        po = []
        for o in orders:
            if str(o.get("item")) != iid:
                continue
            x = {"po_no": o.get("no"), "store": o.get("store"), "qty": num(o.get("qty"))}
            if o.get("received") not in (None, ""):
                x["pending_qty"] = num(float(o.get("qty") or 0) - float(o.get("received") or 0))
            if o.get("due"):
                x["due"] = fmt(o.get("due"))
            if full_access and o.get("rate") not in (None, ""):
                x["rate"] = num(o.get("rate"))
            po.append(scrub({k: v for k, v in x.items() if v not in (None, "")}, full_access))
        ind = [{k: v for k, v in {"indent_no": r.get("no"), "store": r.get("store"), "qty": num(r.get("qty")),
                                  "required_by": fmt(r.get("required_by")) or None}.items() if v not in (None, "")}
               for r in indents if str(r.get("item")) == iid]
        row = {"material": it.get("name"), "code": it.get("code"), "unit": it.get("unit"),
               "stores": list(stores.values()) or "no stock recorded" + (f" at '{place}'" if place else ""),
               "open_pos": po[:8] or None, "open_indents": ind[:8] or None}
        out.append({k: v for k, v in row.items() if v not in (None, "")})
    res = {"items": out}
    if found > len(items):
        res["other_matches"] = found - len(items)
    return res


def low_for(place, num):
    """Items at or below their HighRise reorder level. Raises HighRiseUnavailable."""
    if not mapped():
        raise HighRiseUnavailable("HighRise store tables are not mapped yet")
    rs, st, it = _sec("reorder"), _sec("stock"), HR_MAP["items"]
    if not (rs and st):
        return None
    lv = hr_q(f"SELECT TOP 1000 {ident(rs['item'])} AS item, {ident(rs['store'])} AS store, "
              f"MAX({ident(rs['level'])}) AS lvl FROM {_from(rs)}{_where(rs, _store_cond(rs, place))} "
              f"GROUP BY {ident(rs['item'])}, {ident(rs['store'])}", 1000)
    lv = [r for r in lv if num(r.get("lvl")) > 0]
    if not lv:
        return {"items": [], "levels": 0}
    ids = sorted({str(r["item"]) for r in lv})[:900]
    oh = _grouped("stock", ids, place, lambda s: f"SUM({ident(s['qty'])})", "qty") or {}
    id_cond = ident(it["id"]) + " IN (" + _in(ids) + ")"
    names = {str(r["id"]): r for r in hr_q(
        f"SELECT TOP 1000 {ident(it['id'])} AS id, {ident(it['name'])} AS name"
        + (f", {ident(it['unit'])} AS unit" if it.get("unit") else "")
        + f" FROM {_from(it)}{_where(it, id_cond)}", 1000)}
    low = []
    for r in lv:
        k = (str(r["item"]), str(r.get("store") or "").strip())
        have = num(oh.get(k))
        if have <= num(r["lvl"]):
            n = names.get(k[0], {})
            low.append({"store": k[1], "material": n.get("name") or k[0], "unit": n.get("unit"),
                        "on_hand": have, "reorder_level": num(r["lvl"])})
    low.sort(key=lambda x: (x["store"], x["on_hand"] - x["reorder_level"]))
    return {"items": low, "levels": len(lv)}
