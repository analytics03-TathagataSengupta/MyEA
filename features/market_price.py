"""
Material market price from the internet, for the Purchase Dept (owner, 01-Jan-2027:
"Purchase Dept can ask for Material Market Price ... cheapest and average price with
5 sources ... with contact, map by Emp Id").

market_price(material, spec?, unit?, city?) answers with:
  * web quotes: Claude's server-side web search / web fetch over the whole internet, for
    ANY material (owner, 01-Jan-2027: "it may be any Material not always in Highrise");
    Indian marketplaces (IndiaMART, TradeIndia, Moglix, ...) are preferred, not required.
    MARKET_PRICE_DOMAINS (.env, comma-separated) limits it to those sites if ever set. Every quote
    must carry a URL that the search or fetch actually returned -- a quote whose URL
    is not among the results is dropped, so no price, seller or phone is invented.
    Seller contact is only what the listing itself publishes.
  * cheapest and average over the quotes in the most common unit, and up to 5 sources
    (cheapest first, one per seller).
  * Alcove's LAST APPROVED PRICE of the material in HighRise, when there is one (owner,
    01-Jan-2027): the latest approved Quotation Comparison rate (RateMaster_Detail +
    QuotComp_Detail_Web.Is_Approved = 1), any project, with supplier, date, tax scheme,
    approved by. Shown in every answer; "none in HighRise" when the material is not there.
  * only when asked (include_erp): Alcove's last PO rates from HighRise too.

Who (by Emp Id): full access, anyone whose Employee_Master Department is Purchase /
Procurement, and the codes in MARKET_PRICE_CODES (.env, comma-separated).
Read-only: nothing is written anywhere. Results are cached 6 hours per question.
"""

import json
import logging
import re
import statistics
import time

import config
import tasks

log = logging.getLogger("features.market_price")

NAME = "market_price"
PROMPT = ("- Material market price (Purchase Dept): market_price(material, spec, unit, city) searches "
          "the internet for ANY material (Indian marketplaces first) and gives the cheapest and average "
          "price, up to 5 sources with seller, city, price, unit, GST basis, the seller's contact as listed "
          "and the link. Also show Alcove's last approved price from HighRise (highrise_last_approved) when "
          "the tool gives one, with its date, unit, supplier and the HighRise material it matched; add "
          "include_erp=true only if they also want past PO rates. Where a seller's contact is empty "
          "(marketplaces often hide the number), say to contact them through the listing link. Say prices "
          "are indicative listings (not quotations), give the links, and never add a price, seller or "
          "phone the tool did not return.")

_PURCHASE_DEPT = re.compile(r"purchas|procure", re.I)
SOURCES = 5
CACHE_TTL = 6 * 3600
MAX_TURNS = 4
_cache = {}


def _codes():
    raw = getattr(config, "MARKET_PRICE_CODES", None)
    if raw is None:
        import os
        raw = os.environ.get("MARKET_PRICE_CODES", "")
    if isinstance(raw, str):
        raw = raw.split(",")
    return {str(c).strip().upper() for c in raw if str(c).strip()}


def domains():
    """Sites the search is LIMITED to: empty = the whole internet (default)."""
    import os
    raw = os.environ.get("MARKET_PRICE_DOMAINS", "")
    return [d.strip().lower() for d in raw.split(",") if d.strip()]


def may_use(scope):
    me = scope.me or {}
    mine = {str(c or "").strip().upper() for c in [me.get("emp_code"), *(me.get("aliases") or [])]}
    return bool(scope.all_access or _PURCHASE_DEPT.search(me.get("department") or "") or mine & _codes())


TOOLS = [
    {"name": "market_price", "who": may_use,
     "description": "Market price of ANY material, searched on the internet (IndiaMART, TradeIndia, Moglix, "
                    "IndustryBuying, Infra.Market, brand / dealer sites, ...): cheapest and average price, up to "
                    "5 sources with seller, city, price, unit, GST basis, contact as listed and link; plus Alcove's "
                    "last approved price of the material in HighRise when there is one. Optionally past "
                    "HighRise PO rates (include_erp). Takes up to a minute.",
     "input_schema": {"type": "object", "properties": {
         "material": {"type": "string", "description": "e.g. 'OPC 53 grade cement', 'TMT bar 12 mm Fe500D'"},
         "spec": {"type": "string", "description": "grade / size / brand / make, if any"},
         "unit": {"type": "string", "description": "unit to price in, e.g. bag, kg, MT, nos, sqft, m"},
         "city": {"type": "string", "description": "where to buy (default Kolkata)"},
         "include_erp": {"type": "boolean", "description": "also add Alcove's past HighRise PO rates (default false)"}},
         "required": ["material"], "additionalProperties": False}},
]


# ── the web search ──────────────────────────────────────────────────────────
_SYSTEM = """You find current market prices of construction / building materials in India for a \
purchase department. Use web_search (and web_fetch to open a listing when the price, unit or seller \
contact is not in the search result). Any material: search the whole internet, preferring Indian B2B \
marketplaces (IndiaMART, TradeIndia, ExportersIndia, Moglix, IndustryBuying, Infra.Market, BuildersMART, \
Amazon.in, JustDial) and brand / dealer / distributor sites. Look for at least 6 different sellers, \
nearest to the buyer's city first, prices in Indian rupees.

Rules:
- Only prices you actually saw in a search result or fetched page. Never estimate or invent a price, \
seller, city or phone number.
- url must be the exact URL of the page or search result where you saw that price.
- contact: the seller's phone / mobile / email only if it is printed on that page; otherwise "".
- price_inr: the number per one unit, in rupees (no symbols). If a range is shown, take the lower figure \
and say so in note.
- gst: "incl" / "excl" / "unknown" as the listing states.
- Skip listings for a different grade, size or material.

End your answer with ONE fenced ```json block, nothing after it, of this shape:
{"unit": "<the unit most quotes use>", "quotes": [{"site": "", "seller": "", "city": "", \
"price_inr": 0, "unit": "", "gst": "unknown", "min_order": "", "contact": "", "url": "", \
"title": "", "note": ""}], "notes": "<one line on how comparable the quotes are>"}"""


def _tools():
    d = domains()
    loc = {"type": "approximate", "country": "IN", "city": "Kolkata", "region": "West Bengal",
           "timezone": "Asia/Kolkata"}
    search = {"type": "web_search_20260318", "name": "web_search", "max_uses": 8, "user_location": loc}
    fetch = {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 6}
    if d:
        search["allowed_domains"] = fetch["allowed_domains"] = d
    return [search, fetch]


def _seen_urls(blocks):
    """Every URL the search / fetch tools returned in these response blocks."""
    out = set()
    for b in blocks or []:
        t = getattr(b, "type", "") if not isinstance(b, dict) else b.get("type", "")
        if t not in ("web_search_tool_result", "web_fetch_tool_result"):
            continue
        content = getattr(b, "content", None) if not isinstance(b, dict) else b.get("content")
        items = content if isinstance(content, list) else [content]
        for it in items:
            url = getattr(it, "url", None) if not isinstance(it, dict) else it.get("url")
            if url:
                out.add(_norm_url(url))
    return out


def _norm_url(u):
    u = str(u or "").strip()
    u = re.sub(r"^https?://(www\.)?", "", u, flags=re.I)
    return u.split("#")[0].rstrip("/").lower()


def _last_json(text):
    m = list(re.finditer(r"```json\s*(\{.*?\})\s*```", text or "", re.S))
    raw = m[-1].group(1) if m else None
    if raw is None:
        i = (text or "").rfind('{"unit"')
        raw = text[i:] if i >= 0 else ""
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _search(material, spec, unit, city):
    import assistant
    import spend
    ask = (f"Material: {material}\n" + (f"Specification: {spec}\n" if spec else "") +
           (f"Price per: {unit}\n" if unit else "") + f"Buyer's city: {city}\n"
           "Find current prices from at least 6 different sellers.")
    messages = [{"role": "user", "content": ask}]
    blocks = []
    resp = None
    for _ in range(MAX_TURNS):
        resp = assistant._call(
            model=config.CLAUDE_MODEL, max_tokens=8000, system=_SYSTEM, tools=_tools(),
            messages=messages, output_config={"effort": spend.effort("medium")},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        blocks.extend(resp.content or [])
        if resp.stop_reason == "refusal":
            raise tasks.ScopeError("The price search was declined; try naming the material differently.")
        if resp.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": resp.content})
    text = "".join(getattr(b, "text", "") for b in (resp.content if resp else []) if getattr(b, "type", "") == "text")
    return _last_json(text), _seen_urls(blocks)


# ── maths ───────────────────────────────────────────────────────────────────
_UNIT_ALIASES = {"bags": "bag", "kgs": "kg", "kilogram": "kg", "tonne": "mt", "ton": "mt", "tons": "mt",
                 "metric ton": "mt", "piece": "nos", "pieces": "nos", "no": "nos", "pcs": "nos", "pc": "nos",
                 "unit": "nos", "square feet": "sqft", "sq ft": "sqft", "sq. ft.": "sqft", "meter": "m",
                 "metre": "m", "mtr": "m", "litre": "l", "liter": "l", "ltr": "l", "cft": "cft", "cum": "cum"}


def _unit(u):
    """'per Bag (50 kg)' -> 'bag'; 'Kgs' -> 'kg'."""
    u = re.sub(r"\(.*?\)|\[.*?\]", " ", str(u or "").lower())
    u = re.sub(r"^\s*(per|/|1)\s*", "", u)
    u = re.sub(r"\s+", " ", u).strip(" .-")
    return _UNIT_ALIASES.get(u, u)


def _num(v):
    try:
        f = float(str(v).replace(",", "").replace("₹", "").strip())
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def summarise(data, seen, want_unit=""):
    """Verified quotes -> cheapest, average, up to SOURCES sources (one per seller)."""
    quotes, dropped = [], 0
    for q in (data or {}).get("quotes") or []:
        price = _num(q.get("price_inr"))
        url = str(q.get("url") or "").strip()
        if not price or not url or _norm_url(url) not in seen:
            dropped += 1
            continue
        quotes.append({"site": str(q.get("site") or "").strip(), "seller": str(q.get("seller") or "").strip(),
                       "city": str(q.get("city") or "").strip(), "price_inr": round(price, 2),
                       "unit": _unit(q.get("unit")), "gst": q.get("gst") if q.get("gst") in ("incl", "excl") else "unknown",
                       "min_order": str(q.get("min_order") or "").strip(),
                       "contact": str(q.get("contact") or "").strip(), "url": url,
                       "title": str(q.get("title") or "").strip()[:140], "note": str(q.get("note") or "").strip()[:140]})
    if not quotes:
        return {"quotes_found": 0, "dropped_unverified": dropped}
    units = [q["unit"] for q in quotes if q["unit"]]
    unit = _unit(want_unit) if want_unit and _unit(want_unit) in units else (
        max(set(units), key=units.count) if units else "")
    same = [q for q in quotes if q["unit"] == unit] if unit else quotes
    same.sort(key=lambda q: q["price_inr"])
    prices = [q["price_inr"] for q in same]
    sources, sellers = [], set()
    for q in same:
        key = (q["seller"] or q["url"]).lower()
        if key in sellers:
            continue
        sellers.add(key)
        sources.append(q)
        if len(sources) == SOURCES:
            break
    cheapest = same[0]
    out = {"unit": unit or "as listed", "quotes_found": len(same), "cheapest_inr": cheapest["price_inr"],
           "cheapest_from": f"{cheapest['seller'] or cheapest['site']}" + (f", {cheapest['city']}" if cheapest["city"] else ""),
           "average_inr": round(statistics.mean(prices), 2), "median_inr": round(statistics.median(prices), 2),
           "highest_inr": prices[-1], "sources": sources}
    if len(sources) < SOURCES:
        out["fewer_sources"] = f"only {len(sources)} seller(s) with a verifiable price in {unit or 'one unit'}"
    other = len(quotes) - len(same)
    if other:
        out["other_unit_quotes"] = other
    if dropped:
        out["dropped_unverified"] = dropped
    if (data or {}).get("notes"):
        out["comparability"] = str(data["notes"])[:300]
    return out


# ── Alcove's own last purchases (HighRise) ──────────────────────────────────
def _words(text):
    return [w for w in re.sub(r"[^A-Za-z0-9 .]", " ", str(text or "")).split() if len(w) >= 2][:4]


def erp_last_rates(material, spec="", limit=6):
    import highrise_direct
    if not highrise_direct.configured():
        return {"note": "HighRise is not connected to the bot just now."}
    words = _words(f"{material} {spec}") or _words(material)
    if not words:
        return {"note": "No material words to match in HighRise."}
    where = " AND ".join(f"ML.Material_Name LIKE '%{w.replace(chr(39), '')}%'" for w in words)
    sql = f"""SELECT TOP {int(limit)} PH.Po_Date AS po_date, PH.PO_SrNo AS po_no,
                     LTRIM(RTRIM(ML.Material_Name)) AS material, LTRIM(RTRIM(UL.Unit_Name)) AS unit,
                     PD.Rate AS rate_inr, PD.Qty AS qty, LTRIM(RTRIM(S.SuppNm)) AS supplier,
                     LTRIM(RTRIM(PJ.ProjNm)) AS project
                FROM HighrisePurchase.dbo.PO_Detail PD
                JOIN HighrisePurchase.dbo.PO_Header PH ON PH.PO_No = PD.PO_No
                JOIN HighriseEngineering.dbo.Material_Lib ML ON ML.Material_No = PD.Material_No
                LEFT JOIN HighriseEngineering.dbo.Unit_LIB UL ON UL.Unit_No = ML.Unit_Technical
                LEFT JOIN HighrisePurchase.dbo.Supplier S ON S.SuppNo = PH.Supplier_Id
                LEFT JOIN HighriseEngineering.dbo.Project PJ ON PJ.ProjNo = PH.Project_Id
               WHERE {where} AND ISNULL(PD.Rate, 0) > 0
               ORDER BY PH.Po_Date DESC, PD.PODetail_Id DESC"""
    try:
        rows = highrise_direct.rows(sql, "HighrisePurchase", limit=limit)
    except Exception as exc:  # noqa: BLE001 - the web price still answers
        log.warning("HighRise last rates failed: %s", exc)
        return {"note": "Could not read HighRise just now."}
    out = []
    for r in rows:
        d = {k: (v.strip() if isinstance(v, str) else v) for k, v in r.items() if v not in (None, "")}
        if hasattr(d.get("po_date"), "strftime"):
            d["po_date"] = d["po_date"].strftime("%d-%b-%Y")
        for k in ("rate_inr", "qty"):
            if k in d:
                d[k] = float(d[k])
        out.append(d)
    return {"last_purchases": out} if out else {"note": "No HighRise PO found for this material name."}


_GENERIC = {"grade", "size", "brand", "make", "quality", "type", "material", "materials", "price", "rate",
            "best", "for", "the", "and", "of", "with", "per", "bag", "bags", "kg", "nos", "piece"}


def _match_sets(material, spec=""):
    """Word sets to try in HighRise, most specific first: all words, then shorter."""
    words = [w for w in _words(f"{material} {spec}") + _words(material) if w.lower() not in _GENERIC]
    words = list(dict.fromkeys(words))[:5]
    if not words:
        return []
    sets = [words]
    if len(words) > 2:              # then every set with one word left out (shortest word first)
        for w in sorted(words, key=len):
            sets.append([x for x in words if x != w])
    return sets


def last_approved(material, spec="", limit=3):
    """Latest approved Quotation Comparison rate(s) of the material, any project."""
    import highrise_direct
    if not highrise_direct.configured():
        return {"note": "HighRise is not connected to the bot just now."}
    try:
        for ws in _match_sets(material, spec):
            where = " AND ".join(f"ML.Material_Name LIKE '%{w.replace(chr(39), '')}%'" for w in ws)
            rows = highrise_direct.rows(f"""
                SELECT TOP {int(limit)} RD.RMDetail_Date AS approved_rate_date,
                       LTRIM(RTRIM(ML.Material_Name)) AS highrise_material, LTRIM(RTRIM(UC.Unit_Name)) AS unit,
                       RD.Net_Rate AS rate_inr, ISNULL(RD.Discount, 0) AS discount,
                       LTRIM(RTRIM(TX.Tax_Scheme_Name)) AS tax_scheme, LTRIM(RTRIM(S.SuppNm)) AS supplier,
                       LTRIM(RTRIM(QD.Approved_By)) AS approved_by, LTRIM(RTRIM(PJ.ProjNm)) AS project
                  FROM HighrisePurchase.dbo.RateMaster_Detail RD
                  JOIN HighrisePurchase.dbo.QuotComp_Detail_Web QD
                       ON QD.QuotCompDetail_ID = RD.QuotCompDetail_ID AND QD.Is_Approved = 1
                  JOIN HighrisePurchase.dbo.QuotComp_Header_Web QH ON QH.QuotComp_Id = QD.QuotComp_Id
                  JOIN HighriseEngineering.dbo.Material_Lib ML ON ML.Material_No = RD.Material_Id
                  LEFT JOIN HighrisePurchase.dbo.Supplier S ON S.SuppNo = RD.Supplier_Id
                  LEFT JOIN HighriseEngineering.dbo.Unit_LIB UC ON UC.Unit_No = RD.Unit_Commercial
                  LEFT JOIN HighrisePurchase.dbo.Tax TX ON TX.Tax_Scheme_Id = RD.TaxScheme_id
                  LEFT JOIN HighriseEngineering.dbo.Project PJ ON PJ.ProjNo = QH.Project_Id
                 WHERE {where} AND ISNULL(RD.Net_Rate, 0) > 0
                 ORDER BY RD.RMDetail_Date DESC, RD.RMDetail_Id DESC""", "HighrisePurchase", limit=limit)
            if rows:
                out = [_clean_row(r) for r in rows]
                return {"last_approved": out[0], "earlier_approved": out[1:],
                        "matched_on": " ".join(ws),
                        "note": "Check highrise_material is the same item (grade / size) before comparing."}
    except Exception as exc:  # noqa: BLE001 - the web price still answers
        log.warning("HighRise last approved price failed: %s", exc)
        return {"note": "Could not read HighRise just now."}
    return {"note": "No approved price for this material in HighRise."}


def _clean_row(r):
    d = {k: (v.strip() if isinstance(v, str) else v) for k, v in r.items() if v not in (None, "")}
    for k, v in list(d.items()):
        if hasattr(v, "strftime"):
            d[k] = v.strftime("%d-%b-%Y")
        elif k.endswith("date") and isinstance(v, str) and re.match(r"\d{4}-\d{2}-\d{2}", v):
            from datetime import datetime
            d[k] = datetime.strptime(v[:10], "%Y-%m-%d").strftime("%d-%b-%Y")
        elif k in ("rate_inr", "qty", "discount"):
            d[k] = float(v)
    if not d.get("discount"):
        d.pop("discount", None)
    return d


# ── tool ────────────────────────────────────────────────────────────────────
def run(scope, phone, name, args, state):
    if name != "market_price":
        raise tasks.ScopeError("Unknown tool.")
    material = re.sub(r"\s+", " ", str(args.get("material") or "")).strip()[:120]
    if len(material) < 3:
        raise tasks.ScopeError("Which material? Give its name (and grade / size if any).")
    spec = re.sub(r"\s+", " ", str(args.get("spec") or "")).strip()[:120]
    unit = str(args.get("unit") or "").strip()[:20]
    city = str(args.get("city") or "Kolkata").strip()[:40] or "Kolkata"
    key = "|".join(x.lower() for x in (material, spec, unit, city))
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        web = dict(hit[1], cached_minutes_ago=int((time.time() - hit[0]) / 60))
    else:
        try:
            data, seen = _search(material, spec, unit, city)
        except tasks.ScopeError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("market price search failed: %s", exc)
            raise tasks.ScopeError("The internet price search failed just now; try again in a few minutes.")
        web = summarise(data, seen, unit)
        web["searched"] = time.strftime("%d-%b-%Y %H:%M")
        web["sites"] = ", ".join(domains()) or "whole internet"
        if web.get("quotes_found"):
            _cache[key] = (time.time(), web)
    out = {"material": material + (f" ({spec})" if spec else ""), "city": city, "market": web,
           "disclaimer": "Indicative online listing prices, not quotations; confirm rate, GST, freight and "
                         "minimum order with the seller."}
    out["highrise_last_approved"] = last_approved(material, spec)
    if args.get("include_erp"):
        out["alcove_highrise"] = erp_last_rates(material, spec)
    return out


ACTIONS = {}
JOBS = []
