"""
Site store stock (read-only): "how much cement at Sangam store?".

Owner, 11-Dec-2026: site store stock is kept in HighRise (the legacy ERP, SQL
Server), and "HighRise, all access": every active employee may ask about
store stock -- quantities, receipt / issue dates, open POs and indents.
Prices / rates only for the bot's full-access list; vendor contact and bank
details never.

Sources, in order:

1. HighRise (features/_highrise_stock.py, read through the MCP server's
   highrise_query -- the only path to HighRise): item master (fuzzy match),
   stock per store, last receipt / issue, open POs and indents, reorder
   levels. The tables are named in _highrise_stock.HR_MAP once they have been
   read (the VM was down on 11-Dec); until then the answer says HighRise is
   not available rather than guessing.

2. Construction ERP stores, second source and only when it holds stock for
   the material (workspace.alcoverealty.in /stores/stock,
   Construction_ERP/modules/stores.py:136-192), schema construction_erp:
     items          the ERP material library (code, name, category, uom; schema :72-106)
     stock_ledger   every movement, signed; on-hand at a site = SUM(qty)
                    (stock.py:10-18; txn_type GRN / ISSUE / RETURN / XFER_OUT /
                    XFER_IN / ADJUST, schema :666-682)
     stock_buffers  reorder level per site + item (target_qty; zone by
                    toc.stock_zone: GREEN above 2/3 of target, YELLOW above 1/3,
                    RED at or below 1/3, toc.py:307-318; schema :621-632)
     purchase_orders + po_lines   on order = open PO lines (PENDING / ISSUED,
                    qty > received_qty), due on the later of the promised date
                    and the vendor ETA (stock.py:21-38)
     requisitions   ERP indents not yet ordered (DRAFT / PENDING_APPROVAL /
                    APPROVED / RFQ; schema :532-552)
     transfers      IN_TRANSIT to the site (schema :684-697)
   Store = project. Its own access rule still applies (any ERP role on the
   project, stores.py:137-140 -> rbac.projects; features/drawings.py), plus
   the bot's full-access list.

3. Always added, each under its own portal rule:
   * Purchase FMS pipeline on Intrasite (features/purchase.py purchase_list:
     fms_purchase_26.tasks, PO no. and delivery dates; its "view all" /
     "involved" rule);
   * central scaffolding stock when the material is a scaffolding item
     (features/scaffolding.py stock(): requisition_issue, visible to anyone
     signed in, scaffolding_stages.py:387).

Not used: the erp.alcoverealty.in:8080 API (key in source), Gate In/Out
receipts (gate_in_out.gate_in_out: free-text materials, per-link / per-project
rules in APP.py:19060-19077).
"""

import difflib
import re

import tasks
from features import _highrise_stock as hr
from features.drawings import (ERP_DB, ERP_URL, ErpUnavailable, clean, erp_q, fmt, like_words,
                               resolve_projects, visible_project_ids)

NAME = "store_stock"
PROMPT = ("- Store stock (open to every employee): stock_check (material + optional project / store): quantity "
          "and unit per site store from HighRise (the ERP where store stock is kept), last receipt / issue, "
          "reorder level, open POs / indents coming in, plus the Purchase FMS pipeline and, for scaffolding "
          "items, the central scaffolding stock. stock_low (project): items at or below their reorder level. "
          "Never quote rates unless the result includes them.")

OPEN_REQ = ("DRAFT", "PENDING_APPROVAL", "APPROVED", "RFQ")


def _num(v):
    try:
        f = round(float(v or 0), 3)
    except (TypeError, ValueError):
        return 0
    return int(f) if f == int(f) else f


def stock_zone(on_hand, target):
    """toc.py:307-318, unchanged."""
    target = float(target or 0)
    if target <= 0:
        return "GREEN"
    ratio = float(on_hand or 0) / target
    if ratio > 2.0 / 3.0:
        return "GREEN"
    if ratio > 1.0 / 3.0:
        return "YELLOW"
    return "RED"


def _ids(xs):
    return ",".join(str(int(x)) for x in xs) or "0"


# ── material match against the ERP material library ───────────────────────
def match_items(material, limit=5):
    words = [w for w in clean(material).lower().split() if len(w) >= 2]
    if not words:
        raise tasks.ScopeError("Name the material (at least two letters).")
    q = like_words(material)
    cols = "id, code, name, category, uom"
    rows = erp_q(f"SELECT {cols} FROM {ERP_DB}.items WHERE is_view = 1 AND (name LIKE '{q}' OR code LIKE '{q}' "
                 f"OR category LIKE '{q}') ORDER BY name", limit=60)
    if not rows:
        ors = " OR ".join(f"name LIKE '%{w}%' OR category LIKE '%{w}%'" for w in words if len(w) >= 3)
        if ors:
            rows = erp_q(f"SELECT {cols} FROM {ERP_DB}.items WHERE is_view = 1 AND ({ors}) ORDER BY name", limit=200)
    want = " ".join(words)

    def score(r):
        name = str(r.get("name") or "").lower()
        hits = sum(1 for w in words if w in name or w in str(r.get("code") or "").lower())
        return (hits, difflib.SequenceMatcher(None, want, name).ratio())

    ranked = sorted(rows, key=score, reverse=True)
    if ranked and score(ranked[0])[0] == 0 and score(ranked[0])[1] < 0.5:
        ranked = []
    return ranked[:limit], len(rows)


# ── extras: Purchase FMS pipeline and scaffolding ─────────────────────────
def purchase_pipeline(scope, material, project):
    try:
        from features import purchase
        out = purchase.purchase_list(scope, project=project or "", material=material or "")
    except tasks.ScopeError as exc:
        return {"note": str(exc)}
    except Exception:  # noqa: BLE001 - the extra must never sink the answer
        return {"note": "The Purchase FMS could not be read just now."}
    keep = ("task_id", "material", "project", "qty", "unit", "stage", "current_step", "po_no",
            "po_delivery_date", "po_revised_delivery_date", "required_by", "deadline", "overdue_by")
    items = [{k: t[k] for k in keep if t.get(k) not in (None, "")} for t in out.get("tasks", [])[:8]]
    res = {"visible": out.get("visible"), "open_tasks": items}
    more = len(out.get("tasks", [])) - len(items) + int(out.get("not_listed") or 0)
    if more > 0:
        res["more"] = more
    return res


def scaffolding_stock(scope, material):
    want = re.sub(r"\s+", " ", clean(material).lower())
    if len(want) < 3:
        return None
    try:
        names = tasks._q("SELECT materials_name FROM requisition_issue.material_stock_opening",
                         database="requisition_issue", limit=500)
        if not any(want in str(n.get("materials_name") or "").lower() for n in names):
            return None
        from features import scaffolding
        res = scaffolding.stock(scope, want)
    except Exception:  # noqa: BLE001
        return None
    keep = ("material", "available", "on_site", "counted", "counted_on")
    return {"where": "central scaffolding stock (portal /scaffolding, Stock tab)",
            "stock": [{k: r.get(k) for k in keep} for r in res.get("stock", [])[:10]],
            "note": res.get("note")}


# ── stock_check ────────────────────────────────────────────────────────────
def _erp_stock(scope, material, project):
    visible = visible_project_ids(scope)
    if visible is not None and not visible:
        return {"refused": "You have no Construction ERP role, so its Stock page is not open to you."}
    projects = resolve_projects(scope, project, visible)
    if not projects:
        return {"refused": "No Construction ERP project is open to you."}
    items, n_found = match_items(material)
    if not items:
        return {"no_match": f"No material in the ERP material library matches '{clean(material)}'."}
    pnames = {int(p["id"]): p.get("code") or p.get("name") for p in projects}
    pids, iids = list(pnames), [int(i["id"]) for i in items]
    pin, iin = _ids(pids), _ids(iids)
    led = erp_q(f"SELECT project_id, item_id, SUM(qty) AS q, "
                f"MAX(CASE WHEN txn_type IN ('GRN','XFER_IN') THEN ts END) AS last_in, "
                f"MAX(CASE WHEN txn_type = 'ISSUE' THEN ts END) AS last_issue "
                f"FROM {ERP_DB}.stock_ledger WHERE is_view = 1 AND project_id IN ({pin}) AND item_id IN ({iin}) "
                f"GROUP BY project_id, item_id", limit=1000)
    buf = erp_q(f"SELECT project_id, item_id, target_qty FROM {ERP_DB}.stock_buffers WHERE is_view = 1 "
                f"AND project_id IN ({pin}) AND item_id IN ({iin})", limit=1000)
    pos = erp_q(f"SELECT po.project_id, l.item_id, po.po_no, l.qty - l.received_qty AS open_qty, po.status, "
                f"po.promised_date, po.vendor_eta FROM {ERP_DB}.po_lines l "
                f"JOIN {ERP_DB}.purchase_orders po ON po.id = l.po_id "
                f"WHERE po.project_id IN ({pin}) AND l.item_id IN ({iin}) AND po.status IN ('PENDING','ISSUED') "
                f"AND po.is_view = 1 AND l.is_view = 1 AND l.qty > l.received_qty "
                f"ORDER BY po.promised_date", limit=200)
    reqs = erp_q(f"SELECT id, project_id, item_id, qty, required_by, status FROM {ERP_DB}.requisitions "
                 f"WHERE is_view = 1 AND project_id IN ({pin}) AND item_id IN ({iin}) "
                 f"AND status IN ({','.join(repr(s) for s in OPEN_REQ)}) ORDER BY required_by", limit=200)
    xfer = erp_q(f"SELECT to_project_id AS project_id, item_id, SUM(qty) AS q FROM {ERP_DB}.transfers "
                 f"WHERE is_view = 1 AND status = 'IN_TRANSIT' AND to_project_id IN ({pin}) AND item_id IN ({iin}) "
                 f"GROUP BY to_project_id, item_id", limit=200)
    key = lambda r: (int(r["project_id"]), int(r["item_id"]))  # noqa: E731
    led_m = {key(r): r for r in led}
    buf_m = {key(r): r for r in buf}
    xfer_m = {key(r): _num(r.get("q")) for r in xfer}
    out = []
    for it in items:
        iid = int(it["id"])
        stores = []
        for pid in pids:
            k = (pid, iid)
            l, b = led_m.get(k), buf_m.get(k)
            my_pos = [p for p in pos if key(p) == k]
            my_req = [r for r in reqs if key(r) == k]
            if not (l or b or my_pos or my_req or xfer_m.get(k)):
                continue
            oh = _num(l.get("q")) if l else 0
            s = {"store": pnames[pid], "on_hand": oh,
                 "last_receipt": fmt(l.get("last_in")) if l else None,
                 "last_issue": fmt(l.get("last_issue")) if l else None}
            if b:
                s["reorder_target"] = _num(b.get("target_qty"))
                s["zone"] = stock_zone(oh, b.get("target_qty"))
            if my_pos:
                s["on_order"] = _num(sum(float(p.get("open_qty") or 0) for p in my_pos))
                s["open_pos"] = [{"po_no": p.get("po_no"), "qty": _num(p.get("open_qty")), "status": p.get("status"),
                                  "due": fmt(max(str(p.get("promised_date") or ""), str(p.get("vendor_eta") or "")))}
                                 for p in my_pos[:5]]
            if my_req:
                s["open_indents"] = [{"indent": r.get("id"), "qty": _num(r.get("qty")), "status": r.get("status"),
                                      "required_by": fmt(r.get("required_by")) or None} for r in my_req[:5]]
            if xfer_m.get(k):
                s["in_transit"] = xfer_m[k]
            stores.append({k2: v for k2, v in s.items() if v not in (None, "")})
        out.append({"material": it.get("name"), "code": it.get("code"), "unit": it.get("uom"),
                    "category": it.get("category"),
                    "stores": stores or "no stock, order or indent at the stores open to you"})
    res = {"items": out}
    if n_found > len(items):
        res["other_matches"] = n_found - len(items)
    if len(pids) == 1:
        res["portal"] = f"{ERP_URL}/stores/stock?project={pids[0]}"
    return res


def _erp_has_stock(res):
    return any(isinstance(i.get("stores"), list) and any(s.get("on_hand") for s in i["stores"])
               for i in (res or {}).get("items", []))


def _hr_note(exc):
    return {"available": False,
            "note": f"HighRise (where site store stock is kept) is not available: {exc}. Try again later."}


def stock_check(scope, args):
    material = (args.get("material") or "").strip()
    project = (args.get("project") or "").strip()
    if not clean(material):
        raise tasks.ScopeError("Name the material.")
    out = {"as_of": tasks.now().strftime("%d %b %Y %H:%M")}
    try:
        out["highrise"] = hr.stock_for(material, project, bool(scope.all_access), fmt, _num)
    except hr.HighRiseUnavailable as exc:
        out["highrise"] = _hr_note(exc)
    try:                                  # second source, only when it holds something
        erp = _erp_stock(scope, material, project)
        if _erp_has_stock(erp):
            out["construction_erp"] = erp
    except (ErpUnavailable, tasks.ScopeError):
        pass
    out["purchase_fms"] = purchase_pipeline(scope, material, project)
    sc = scaffolding_stock(scope, material)
    if sc:
        out["scaffolding"] = sc
    return out


# ── stock_low ──────────────────────────────────────────────────────────────
def stock_low(scope, args):
    project = (args.get("project") or "").strip()
    hr_out = None
    try:
        hr_out = hr.low_for(project, _num)
    except hr.HighRiseUnavailable as exc:
        hr_note = _hr_note(exc)
    else:
        hr_note = None
    if hr_out and hr_out.get("levels"):
        return {"source": "HighRise", "low": hr_out["items"][:60], "count": len(hr_out["items"]),
                "with_reorder_level": hr_out["levels"],
                "rule": "At or below the HighRise reorder level.",
                **({"not_listed": len(hr_out["items"]) - 60} if len(hr_out["items"]) > 60 else {})}
    try:
        erp = _erp_low(scope, project)
    except (ErpUnavailable, tasks.ScopeError):
        erp = None
    if erp and erp.get("low") is not None and (erp.get("low") or erp.get("green")):
        return dict(erp, source="Construction ERP")
    return {"note": "No reorder levels found"
            + (" in HighRise" if hr_out is not None else "")
            + (f" for '{clean(project)}'" if project else "") + ".",
            **({"highrise": hr_note} if hr_note else {})}


def _erp_low(scope, project):
    try:
        visible = visible_project_ids(scope)
        if visible is not None and not visible:
            raise tasks.ScopeError("You have no Construction ERP role, so its Stock page is not open to you.")
        projects = resolve_projects(scope, project, visible)
        if not projects:
            raise tasks.ScopeError("No Construction ERP project is open to you.")
        pnames = {int(p["id"]): p.get("code") or p.get("name") for p in projects}
        pin = _ids(pnames)
        buf = erp_q(f"SELECT b.project_id, b.item_id, b.target_qty, i.code, i.name, i.uom "
                    f"FROM {ERP_DB}.stock_buffers b JOIN {ERP_DB}.items i ON i.id = b.item_id "
                    f"WHERE b.is_view = 1 AND b.project_id IN ({pin})", limit=2000)
        if not buf:
            return None
        iin = _ids({int(b["item_id"]) for b in buf})
        oh = {(int(r["project_id"]), int(r["item_id"])): float(r.get("q") or 0) for r in erp_q(
            f"SELECT project_id, item_id, SUM(qty) AS q FROM {ERP_DB}.stock_ledger WHERE is_view = 1 "
            f"AND project_id IN ({pin}) AND item_id IN ({iin}) GROUP BY project_id, item_id", limit=5000)}
        oo = {}
        for r in erp_q(f"SELECT po.project_id, l.item_id, SUM(l.qty - l.received_qty) AS q FROM {ERP_DB}.po_lines l "
                       f"JOIN {ERP_DB}.purchase_orders po ON po.id = l.po_id WHERE po.project_id IN ({pin}) "
                       f"AND po.status IN ('PENDING','ISSUED') AND po.is_view = 1 AND l.is_view = 1 "
                       f"AND l.qty > l.received_qty GROUP BY po.project_id, l.item_id", limit=5000):
            oo[(int(r["project_id"]), int(r["item_id"]))] = float(r.get("q") or 0)
    except ErpUnavailable:
        return None
    low, green = [], 0
    for b in buf:
        k = (int(b["project_id"]), int(b["item_id"]))
        z = stock_zone(oh.get(k, 0), b.get("target_qty"))
        if z == "GREEN":
            green += 1
            continue
        target = float(b.get("target_qty") or 0)
        low.append({"store": pnames[k[0]], "material": b.get("name"), "code": b.get("code"), "unit": b.get("uom"),
                    "zone": z, "on_hand": _num(oh.get(k, 0)), "target": _num(target),
                    "on_order": _num(oo.get(k, 0)),
                    "to_order": _num(max(0.0, target - oh.get(k, 0) - oo.get(k, 0)))})   # toc.replenish_qty
    low.sort(key=lambda x: (x["zone"] != "RED", x["store"], -(x["to_order"] or 0)))
    return {"low": low[:60], "red": sum(1 for x in low if x["zone"] == "RED"),
            "yellow": sum(1 for x in low if x["zone"] == "YELLOW"), "green": green,
            "rule": "RED: on hand at or below 1/3 of the reorder target; YELLOW: up to 2/3 (ERP buffer zones).",
            **({"not_listed": len(low) - 60} if len(low) > 60 else {})}


def run(scope, phone, name, args, state):
    if name == "stock_check":
        return stock_check(scope, args)
    if name == "stock_low":
        return stock_low(scope, args)
    raise tasks.ScopeError("Unknown stock tool.")


TOOLS = [
    {"name": "stock_check", "who": "all",
     "description": "How much of a material is in the site stores: fuzzy match against the HighRise item master, "
                    "quantity + unit per store, last receipt and issue dates, reorder level, open POs (with due "
                    "dates) and open indents; the Construction ERP when it also holds stock; the Purchase FMS "
                    "pipeline for that material and, for scaffolding items, the central scaffolding stock. Use for "
                    "'how much cement at Sangam', 'TMT bar stock', 'what cement is coming'.",
     "input_schema": {"type": "object", "properties": {
         "material": {"type": "string"},
         "project": {"type": "string", "description": "project / site store, e.g. Sangam"}},
         "required": ["material"], "additionalProperties": False}},
    {"name": "stock_low", "who": "all",
     "description": "Materials at or below their reorder level for a project / store: HighRise reorder levels, "
                    "else the Construction ERP stock buffers (RED / YELLOW zones, quantity to order).",
     "input_schema": {"type": "object", "properties": {"project": {"type": "string"}},
                      "additionalProperties": False}},
]
ACTIONS = {}
JOBS = []
