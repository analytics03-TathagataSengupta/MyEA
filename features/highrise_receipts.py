"""
HighRise GRN (goods received against a PO) from WhatsApp (owner, 27-Dec-2026: "do").

What the web GRN screen does (Site -> GRN, GRN.aspx; AdminTool menu 93 of
module 105): pick the PO, the receiving store of the PO's project, the
supplier's challan number and date, optionally the vehicle; for each PO line
the accepted qty (and challan / rejected qty); each line is saved as its own
GRN by HighrisePurchase.dbo.SP_GRN_InsertUpdate, which takes the rate, taxes
and other charges from the PO, numbers the GRN, adds the stock, links the
indent, sends HighRise's alert and writes the audit trail (see
highrise_writes_receipts.py). Alcove has no GRN approval step (Purchase_Config.
GRN_Approval = 0) and no GRN workflow token: a GRN is final when saved.

The bot does the same, one fixed EXEC per line, after the asker's YES. Before
the summary it checks what the web lets a user pick, and what the procedure
would refuse, so the asker gets a plain answer instead of an SQL error:
  * the asker is linked to a HighRise user (an EA: the Director's) who holds
    the GRN page right (Administrator: all) and rights to the PO's project;
  * the PO is Approved (PO_Status 0), not dated in the future, has the
    supplier's state; the project is open and started;
  * the store belongs to the PO's project (the procedure files the GRN under
    the store's project, so a wrong store would move it);
  * each line is on that PO, accepted qty > 0, received + this <= ordered
    (PO unit), and its approved indent qty equals the PO qty (HighRise's
    "Requisition and PO Quantity found mismatch" check);
  * challan: number (letters, digits, / - . _ space; up to 30), date not in
    the future; the same challan on the same PO line, date, material and store
    is refused (Purchase_Config.GRNchallanNoValidation = 1 for Alcove); the
    same challan number on other GRNs of the supplier is shown as a warning;
  * vehicle: matched to HighRise's vehicle list; an unknown number is not added
    to the list (that is another screen) -- the GRN is saved without a vehicle
    and the number goes in the remark.
Everything is re-checked on YES. If HighRise reports an error after it has
saved (its alert or audit step), the bot looks the GRN up and says so.

Documents: Alcove does not attach challan photos to GRNs in HighRise (no
"GRN Attachment" document, type 26, has ever been logged), so none is asked
for. Uploading files is not done here.

Purchase bills and RA bills are not made from WhatsApp:
  * Purchase bill (PurchaseBillAlfa.aspx -> SP_Web_PurchaseBill_Insert): the
    web page computes and sends the bill amount, the GST per GRN (table
    Typ_GRNBillUpdate, edited to match the supplier's invoice), round-off and
    other-charge bills (Typ_OCBill / Typ_OCLinkage: 70% of Alcove bills carry
    them, most a type-6 round-off of a few paise), TDS account and amount,
    TCS, advance recovery and debit notes. The procedure stores what it is
    given; copying the page's arithmetic would be guessing.
  * RA bill (RABillGeneration.aspx -> SP_Web_RABill_Insert): bills existing
    Work Completion (measurement) entries; the page computes the total,
    retention, TDS, labour cess, insurance, debit / credit notes and advance
    recovery and sends them (Typ_RABill, Typ_WCRABill, Typ_CVoucher).
Both are accounts-team work done at a desk (9 and 11 HighRise users in the
last 90 days). The bot tells people to use the HighRise website for them.
"""

import datetime as dt
import decimal
import re

import features
import highrise_direct
import highrise_writes_receipts as hwr
import tasks
from features import highrise_indent as hi
from features import highrise_workflow as hw

NAME = "highrise_receipts"
PUR = "HighrisePurchase"
GRN_PAGE = (105, 93)              # AdminTool Menu_Master: Site - GRN (GRN.aspx)
MAX_LINES = 10
PO_STATUS = {-3: "cancellation in approval", -2: "in approval", 0: "Approved", 1: "Frozen", 2: "Cancelled",
             3: "Completed (fully received)", 4: "Foreclosed", 5: "UnApproved"}
_CHALLAN = re.compile(r"^[A-Za-z0-9/._\- ]{1,30}$")

PROMPT = ("- HighRise GRN (goods received against a PO; needs the GRN right in HighRise): first highrise_grn_po "
          "with the PO number to get its lines (po_line_id, material, unit, ordered, received, balance) and the "
          "project's stores; then highrise_prepare_grn with po_id, store_id, challan_no, challan_date YYYY-MM-DD, "
          "vehicle_no if given, and lines (po_line_id, qty accepted in the PO unit; rejected_qty / challan_qty only "
          "if they say). Ask for the challan number and date and the store if not given; never guess ids. Show "
          "the summary and ask for YES; nothing is saved until they say yes. Each line becomes its own GRN.\n"
          "- Purchase bills and RA bills cannot be made from WhatsApp (the HighRise page computes the taxes, "
          "TDS, retention and round-off): tell them to use the HighRise website.")


def _q(sql, limit=60, db=PUR):
    return highrise_direct.rows(sql, db, limit=limit)


def _num(v):
    return float(v or 0)


def _clean(text, n):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:n]


# ── who acts ────────────────────────────────────────────────────────────────
def _receiver(scope):
    me = hi._actor(scope)
    if not hi.has_page(me["user"], GRN_PAGE):
        raise tasks.ScopeError(f"HighRise user {me['user']} does not have the GRN right in HighRise.")
    return me


# ── reads ───────────────────────────────────────────────────────────────────
def _pos(project_ids, n=0, po_id=0):
    """POs by number (PO_No or the PO serial) in these projects."""
    pids = ",".join(str(int(p)) for p in project_ids) or "0"
    where = f"PH.PO_No = {int(po_id)}" if po_id else f"(PH.PO_No = {int(n)} OR PH.PO_SrNo = {int(n)})"
    return _q(f"""SELECT TOP 10 PH.PO_No, PH.PO_SrNo, PH.Po_Date, PH.PO_Status, PH.Project_Id,
                         LTRIM(RTRIM(P.ProjNm)) Project, P.Startdt, PH.Supplier_Id, LTRIM(RTRIM(S.Suppnm)) Supplier,
                         ISNULL(PH.State_Id, 0) State_Id, CASE WHEN PH.Po_Date > GETDATE() THEN 1 ELSE 0 END Future
                    FROM HighrisePurchase.dbo.PO_Header PH
                    JOIN HighriseEngineering.dbo.Project P ON P.ProjNo = PH.Project_Id
                    LEFT JOIN HighrisePurchase.dbo.Supplier S ON S.SuppNo = PH.Supplier_Id
                   WHERE {where} AND P.GUID = 504 AND PH.Project_Id IN ({pids})
                   ORDER BY PH.Po_Date DESC""", limit=10)


def _lines(po_id):
    return _q(f"""SELECT PD.PODetail_Id, PD.Material_No, LTRIM(RTRIM(ML.Material_Name)) Material,
                         LTRIM(RTRIM(UL.Unit_Name)) Unit, ISNULL(PD.Brand_Id, 0) Brand_Id, PD.Qty RawQty,
                         CAST(PD.Qty / NULLIF(RMD.Conversion_Factor, 0) AS decimal(18, 4)) Ordered,
                         ISNULL((SELECT SUM(G.Good_Qty) FROM HighrisePurchase.dbo.GRN G
                                  WHERE G.PODetail_id = PD.PODetail_Id AND G.GRN_Status <> 2 AND G.GRN_Type = 1), 0) Received,
                         ISNULL((SELECT SUM(ISNULL(R.Approved_Qty, 0)) FROM HighrisePurchase.dbo.Requisition R
                                  WHERE R.PODetail_Id = PD.PODetail_Id AND R.Procurement_Mode_Id = 1), 0) ReqApproved
                    FROM HighrisePurchase.dbo.PO_Detail PD
                    JOIN HighrisePurchase.dbo.RateMaster_Detail RMD ON RMD.RMDetail_Id = PD.RMDetail_Id
                    JOIN HighriseEngineering.dbo.Material_Lib ML ON ML.Material_No = PD.Material_No
                    LEFT JOIN HighriseEngineering.dbo.Unit_LIB UL ON UL.Unit_No = RMD.Unit_Commercial
                   WHERE PD.PO_No = {int(po_id)}
                   ORDER BY PD.PODetail_Id""", limit=200)


def _stores(project_id):
    return _q(f"""SELECT S.StoreId, LTRIM(RTRIM(S.StoreName)) Store,
                         (SELECT COUNT(*) FROM HighrisePurchase.dbo.GRN G WHERE G.Receiving_Store = S.StoreId
                             AND G.entry_date >= DATEADD(day, -90, GETDATE())) Recent
                    FROM HighrisePurchase.dbo.Store S
                   WHERE S.Project_Id = {int(project_id)}
                   ORDER BY 3 DESC, 2""", limit=60)


def _vehicle(number):
    key = re.sub(r"[^A-Za-z0-9]", "", str(number or "")).upper()[:20]
    if not key:
        return None
    r = _q(f"""SELECT TOP 1 Vehicle_Id, LTRIM(RTRIM(VehicleNo)) VehicleNo FROM HighrisePurchase.dbo.VehicleMaster
                WHERE GUID = 504 AND ISNULL(Status, 0) = 0
                  AND UPPER(REPLACE(REPLACE(REPLACE(REPLACE(VehicleNo, ' ', ''), '-', ''), '.', ''), '/', '')) = '{key}'
                ORDER BY Vehicle_Id DESC""", limit=1)
    return r[0] if r else None


def _same_challan(supplier_id, challan_no):
    """GRNs (not deleted) of this supplier with the same challan number, last ~13 months."""
    return _q(f"""SELECT TOP 20 G.GRN_No, G.GRN_SrNo, G.PODetail_id, G.Mat_No, G.Receiving_Store, G.ProjNo,
                         CONVERT(varchar(10), G.Challan_Date, 120) ChDate
                    FROM HighrisePurchase.dbo.GRN G
                   WHERE G.SuppOrStoreNo = {int(supplier_id)} AND G.GRN_Status <> 2
                     AND LTRIM(RTRIM(G.Challan_No)) = '{challan_no}'
                     AND G.Challan_Date >= DATEADD(day, -400, GETDATE())
                   ORDER BY G.GRN_No DESC""", limit=20)


def _challan_rule(project_id):
    r = _q(f"SELECT TOP 1 ISNULL(GRNchallanNoValidation, 0) v FROM HighrisePurchase.dbo.Purchase_Config "
           f"WHERE Project_Id = {int(project_id)}", limit=1)
    return int(r[0]["v"]) if r else 0


# ── checks ──────────────────────────────────────────────────────────────────
def _po_for(user, po_id=0, n=0):
    projs = hi._user_projects(user)
    rows = _pos([p["ProjNo"] for p in projs], n=n, po_id=po_id)
    if not rows:
        raise tasks.ScopeError(f"No PO {po_id or n} in an open Alcove project that HighRise user {user} has rights to.")
    return rows


def _pick(pos, project=""):
    """Several POs share a printed number (the series is per project): narrow by project words, then to
    the Approved ones (the only ones a GRN can be made against)."""
    words = [w.lower() for w in hi._safe_words(project, 3)]
    if words:
        pos = [p for p in pos if all(w in str(p["Project"]).lower() for w in words)] or pos
    open_ = [p for p in pos if int(p["PO_Status"]) == 0]
    return open_ if len(pos) > 1 and open_ else pos


def _challan_no(v):
    s = re.sub(r"\s+", " ", str(v or "")).strip()
    if not s:
        raise tasks.ScopeError("What is the challan (delivery note) number?")
    if not _CHALLAN.match(s):
        raise tasks.ScopeError("Challan number: letters, digits and / - . _ only, up to 30 characters.")
    return s


def _challan_date(v):
    s = str(v or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            d = dt.datetime.strptime(s, fmt).date()
            break
        except ValueError:
            continue
    else:
        raise tasks.ScopeError(f"Challan date “{s}”: give it as YYYY-MM-DD.")
    if d > dt.date.today():
        raise tasks.ScopeError(f"Challan date {d:%d-%b-%Y} is in the future.")
    if d < dt.date.today() - dt.timedelta(days=400):
        raise tasks.ScopeError(f"Challan date {d:%d-%b-%Y} is more than a year ago; enter it on the HighRise website.")
    return d


def _qty(v, what="Quantity", zero_ok=False):
    if v in (None, ""):
        return decimal.Decimal(0) if zero_ok else hi._qty(v)
    try:
        q = decimal.Decimal(str(v).replace(",", "").strip())
    except (decimal.InvalidOperation, ValueError):
        raise tasks.ScopeError(f"{what} “{v}” is not a number.") from None
    if q < 0 or q >= 100000000 or (q == 0 and not zero_ok):
        raise tasks.ScopeError(f"{what} must be more than 0.")
    return q.quantize(decimal.Decimal("0.0001"))


def _parse_lines(args):
    raw = args.get("lines") or []
    if not isinstance(raw, list) or not raw:
        raise tasks.ScopeError("Which PO lines? Give po_line_id and qty from highrise_grn_po.")
    if len(raw) > MAX_LINES:
        raise tasks.ScopeError(f"At most {MAX_LINES} lines in one go.")
    out = []
    for x in raw:
        try:
            pd_id = int(x.get("po_line_id"))
        except (TypeError, ValueError, AttributeError):
            raise tasks.ScopeError("Each line needs po_line_id from highrise_grn_po.") from None
        good = _qty(x.get("qty"), "Accepted quantity")
        rej = _qty(x.get("rejected_qty"), "Rejected quantity", zero_ok=True)
        ch = x.get("challan_qty")
        ch = _qty(ch, "Challan quantity") if ch not in (None, "") else good + rej
        out.append({"po_line_id": pd_id, "qty": str(good), "rejected_qty": str(rej), "challan_qty": str(ch)})
    if len({l["po_line_id"] for l in out}) != len(out):
        raise tasks.ScopeError("Each PO line once only.")
    return out


def _check(user, po_id, store_id, lines, challan_no, challan_date, vehicle_no=""):
    """Validate everything; returns (po, store, [(line, po line row, warning)], vehicle row or None, notes)."""
    po = _po_for(user, po_id=po_id)[0]
    if int(po["PO_Status"]) != 0:
        raise tasks.ScopeError(f"PO {po['PO_SrNo']} is {PO_STATUS.get(int(po['PO_Status']), po['PO_Status'])}: "
                               "a GRN can be made only against an Approved PO.")
    if int(po.get("Future") or 0):
        raise tasks.ScopeError(f"PO {po['PO_SrNo']} is dated in the future; HighRise needs the GRN after the PO date.")
    if not int(po.get("State_Id") or 0):
        raise tasks.ScopeError(f"PO {po['PO_SrNo']} has no supplier state; HighRise will not take a GRN. Ask purchase.")
    start = po.get("Startdt")
    if start and str(start)[:10] > dt.date.today().isoformat():
        raise tasks.ScopeError(f"{po['Project']} starts on {str(start)[:10]}: no GRN before the project start.")
    store = next((s for s in _stores(po["Project_Id"]) if int(s["StoreId"]) == int(store_id or 0)), None)
    if not store:
        raise tasks.ScopeError(f"Store {store_id} is not a store of {po['Project']}. List them with highrise_grn_po.")
    rows = {int(r["PODetail_Id"]): r for r in _lines(po["PO_No"])}
    same = _same_challan(po["Supplier_Id"], challan_no)
    strict = _challan_rule(po["Project_Id"]) == 1
    out, notes = [], []
    for l in lines:
        r = rows.get(int(l["po_line_id"]))
        if not r:
            raise tasks.ScopeError(f"Line {l['po_line_id']} is not on PO {po['PO_SrNo']}.")
        bal = _num(r["Ordered"]) - _num(r["Received"])
        if float(l["qty"]) > bal + 1e-9:
            raise tasks.ScopeError(f"{r['Material']}: only {max(bal, 0):g} {r.get('Unit') or ''} left to receive on "
                                   f"PO {po['PO_SrNo']} (ordered {_num(r['Ordered']):g}, received {_num(r['Received']):g}).")
        if abs(_num(r["ReqApproved"]) - _num(r["RawQty"])) > 1e-6:
            raise tasks.ScopeError(f"{r['Material']}: the approved indent qty ({_num(r['ReqApproved']):g}) does not "
                                   f"match the PO qty ({_num(r['RawQty']):g}); HighRise refuses the GRN until "
                                   "purchase fixes it.")
        if strict and any(int(g["PODetail_id"]) == int(r["PODetail_Id"]) and int(g["Mat_No"]) == int(r["Material_No"])
                          and int(g["Receiving_Store"]) == int(store["StoreId"])
                          and g["ChDate"] == challan_date.isoformat() for g in same):
            raise tasks.ScopeError(f"{r['Material']}: challan {challan_no} of {challan_date:%d-%b-%Y} is already "
                                   "received on this PO line.")
        warn = ""
        if float(l["challan_qty"]) != float(l["qty"]) + float(l["rejected_qty"]):
            warn = f"challan qty {float(l['challan_qty']):g} ≠ accepted + rejected"
        out.append((l, r, warn))
    if same:
        notes.append(f"challan {challan_no} is already on GRN(s) "
                     + ", ".join(str(g["GRN_SrNo"]) for g in same[:5]) + " of this supplier")
    po_date = str(po.get("Po_Date") or "")[:10]
    if po_date and challan_date.isoformat() < po_date:
        notes.append(f"challan date is before the PO date ({po_date})")
    if challan_date < dt.date.today() - dt.timedelta(days=30):
        notes.append(f"challan is {(dt.date.today() - challan_date).days} days old")
    veh = _vehicle(vehicle_no) if vehicle_no else None
    if vehicle_no and not veh:
        notes.append(f"vehicle {vehicle_no} is not in HighRise's vehicle list: saved without a vehicle, the number "
                     "goes in the remark")
    return po, store, out, veh, notes


def _show_line(r):
    bal = _num(r["Ordered"]) - _num(r["Received"])
    d = {"po_line_id": r["PODetail_Id"], "material": r["Material"], "unit": r.get("Unit") or None,
         "ordered": round(_num(r["Ordered"]), 3), "received": round(_num(r["Received"]), 3),
         "balance": round(max(bal, 0), 3)}
    if abs(_num(r["ReqApproved"]) - _num(r["RawQty"])) > 1e-6:
        d["blocked"] = "approved indent qty does not match the PO qty: HighRise refuses a GRN"
    return {k: v for k, v in d.items() if v is not None}


# ── tools ───────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "highrise_grn_po",
     "description": "For a HighRise GRN: a PO by its number (as printed, or its id) in the asker's HighRise projects, "
                    "with po_id, supplier, status, each line's po_line_id, material, unit, ordered, received and "
                    "balance, and the project's stores (store_id; most used first).",
     "input_schema": {"type": "object", "properties": {
         "po": {"type": "integer", "description": "PO number (serial as printed) or PO id."},
         "project": {"type": "string", "description": "Part of the project name, when the number is in several."}},
         "required": ["po"]},
     "who": hw.identities},
    {"name": "highrise_prepare_grn",
     "description": "Prepare a HighRise GRN against one PO: po_id and store_id from highrise_grn_po, the "
                    "supplier's challan_no and challan_date, vehicle_no if given, and up to 10 lines (po_line_id, "
                    "qty accepted in the PO unit; rejected_qty / challan_qty only if said). Shows the summary; saved "
                    "in HighRise only after the asker's YES.",
     "input_schema": {"type": "object", "properties": {
         "po_id": {"type": "integer"}, "store_id": {"type": "integer"},
         "challan_no": {"type": "string"}, "challan_date": {"type": "string", "description": "YYYY-MM-DD"},
         "vehicle_no": {"type": "string"},
         "lines": {"type": "array", "items": {"type": "object", "properties": {
             "po_line_id": {"type": "integer"}, "qty": {"type": "number"},
             "rejected_qty": {"type": "number"}, "challan_qty": {"type": "number"}},
             "required": ["po_line_id", "qty"]}},
         "remark": {"type": "string"}},
         "required": ["po_id", "store_id", "challan_no", "challan_date", "lines"]},
     "who": hw.identities},
]


def run(scope, phone, name, args, state):
    hw._require_configured()
    me = _receiver(scope)
    if name == "highrise_grn_po":
        try:
            n = int(args.get("po"))
        except (TypeError, ValueError):
            raise tasks.ScopeError("Which PO number?") from None
        pos = _pick(_po_for(me["user"], n=n), args.get("project") or "")
        if len(pos) > 1:
            return {"highrise_user": me["user"], "note": "Several POs have this number; pick one po_id.",
                    "pos": [{"po_id": p["PO_No"], "po_no": p["PO_SrNo"], "project": p["Project"],
                             "supplier": p["Supplier"], "date": str(p["Po_Date"])[:10],
                             "status": PO_STATUS.get(int(p["PO_Status"]), p["PO_Status"])} for p in pos]}
        p = pos[0]
        lines = _lines(p["PO_No"])
        stores = _stores(p["Project_Id"])
        out = {"highrise_user": me["user"], "po_id": p["PO_No"], "po_no": p["PO_SrNo"], "project": p["Project"],
               "supplier": p["Supplier"], "po_date": str(p["Po_Date"])[:10],
               "status": PO_STATUS.get(int(p["PO_Status"]), p["PO_Status"]),
               "lines": [_show_line(r) for r in lines[:40]], "more_lines": len(lines) > 40,
               "stores": [{"store_id": s["StoreId"], "store": s["Store"], "grns_90_days": s["Recent"]}
                          for s in stores[:25]]}
        if int(p["PO_Status"]) != 0:
            out["note"] = "Not Approved / already completed: no GRN can be made against it."
        return out
    if name == "highrise_prepare_grn":
        try:
            po_id, store_id = int(args.get("po_id")), int(args.get("store_id"))
        except (TypeError, ValueError):
            raise tasks.ScopeError("Which PO and store? Look the PO up with highrise_grn_po first.") from None
        ch_no = _challan_no(args.get("challan_no"))
        ch_date = _challan_date(args.get("challan_date"))
        lines = _parse_lines(args)
        vehicle = _clean(args.get("vehicle_no"), 20)
        remark = _clean(args.get("remark"), 120)
        po, store, checked, veh, notes = _check(me["user"], po_id, store_id, lines, ch_no, ch_date, vehicle)
        rows = []
        for l, r, warn in checked:
            extra = []
            if float(l["rejected_qty"]):
                extra.append(f"rejected {float(l['rejected_qty']):g}")
            if float(l["challan_qty"]) != float(l["qty"]):
                extra.append(f"challan qty {float(l['challan_qty']):g}")
            rows.append(f"• {r['Material']} – accepted {float(l['qty']):g} {r.get('Unit') or ''}"
                        + (f" ({', '.join(extra)})" if extra else "")
                        + f"; left after this {_num(r['Ordered']) - _num(r['Received']) - float(l['qty']):g}"
                        + (f"\n  ⚠ {warn}" if warn else ""))
        who = me["user"] + (f" for {me['for']}" if me["for"] else "")
        summary = (f"HighRise: GRN against PO {po['PO_SrNo']} ({po['Supplier']}) – {po['Project']}, as {who}\n"
                   f"Store: {store['Store']}\nChallan: {ch_no} dated {ch_date:%d-%b-%Y}"
                   + (f"\nVehicle: {veh['VehicleNo']}" if veh else (f"\nVehicle: {vehicle} (not in HighRise)" if vehicle else ""))
                   + "\n" + "\n".join(rows)
                   + "".join(f"\n⚠ {n}" for n in notes)
                   + (f"\nRemark: {remark}" if remark else "")
                   + f"\nEach line is saved as its own GRN, dated now; stock is added at once (no GRN approval)."
                   "\nReply YES to save it in HighRise (live), NO to cancel.")
        m = scope.me or {}
        params = {"po_id": po_id, "store_id": store_id, "challan_no": ch_no, "challan_date": ch_date.isoformat(),
                  "vehicle_no": vehicle, "lines": lines, "remark": remark, "uid": me["uid"],
                  "by": m.get("name") or "", "code": m.get("emp_code") or ""}
        return features.propose(phone, NAME, "grn", params, summary, m)
    raise tasks.ScopeError("Unknown HighRise GRN request.")


# ── the confirmed write ─────────────────────────────────────────────────────
def _saved_since(po_line_id, challan_no, user, minutes=15):
    """A GRN this user saved for the line and challan in the last minutes (HighRise may report an error
    from its alert / audit step after the GRN is already committed)."""
    u = re.sub(r"[^A-Za-z0-9._ -]", "", str(user))[:30]
    r = _q(f"""SELECT TOP 1 GRN_No, GRN_SrNo FROM HighrisePurchase.dbo.GRN
                WHERE PODetail_id = {int(po_line_id)} AND LTRIM(RTRIM(Challan_No)) = '{challan_no}'
                  AND LTRIM(RTRIM(User_Name)) = '{u}' AND GRN_Status <> 2
                  AND entry_date >= DATEADD(minute, -{int(minutes)}, GETDATE())
                ORDER BY GRN_No DESC""", limit=1)
    return r[0] if r else None


def _grn(params, actor, phone):
    hw._require_configured()
    scope = tasks.Scope(actor, [actor.get("emp_code")]) if isinstance(actor, dict) else None
    me = next((i for i in (hw.identities(scope) if scope else []) if i["uid"] == int(params.get("uid") or 0)), None)
    if not me:
        return "HighRise: GRN not saved: you are no longer linked to that HighRise user."
    if not hi.has_page(me["user"], GRN_PAGE):
        return f"HighRise: GRN not saved: {me['user']} no longer has the GRN right."
    try:
        ch_no = _challan_no(params.get("challan_no"))
        ch_date = _challan_date(params.get("challan_date"))
        po, store, checked, veh, _notes = _check(me["user"], int(params["po_id"]), int(params["store_id"]),
                                                 params.get("lines") or [], ch_no, ch_date,
                                                 params.get("vehicle_no") or "")
    except tasks.ScopeError as exc:
        return f"HighRise: GRN not saved: {exc}"
    tag = f"[WhatsApp: {params.get('by') or ''} {params.get('code') or ''}" + \
          (f" for {me['for']}" if me["for"] else "") + "]"
    vehicle = params.get("vehicle_no") or ""
    remark = " ".join(x for x in [params.get("remark") or "",
                                  f"Vehicle {vehicle}." if vehicle and not veh else "", tag] if x)[:255]
    out = []
    for l, r, _warn in checked:
        try:
            _g, sr = hwr.create_grn(
                r["PODetail_Id"], r["Material_No"], po["Supplier_Id"], store["StoreId"], po["Project_Id"],
                po["State_Id"], decimal.Decimal(l["qty"]), ch_no, ch_date, me["user"],
                rejected_qty=decimal.Decimal(l.get("rejected_qty") or 0),
                challan_qty=decimal.Decimal(l.get("challan_qty") or l["qty"]),
                vehicle_id=int(veh["Vehicle_Id"]) if veh else 0, brand_id=int(r.get("Brand_Id") or 0), remark=remark)
        except highrise_direct.HighRiseError as exc:
            try:
                saved = _saved_since(r["PODetail_Id"], ch_no, me["user"])
            except highrise_direct.HighRiseError:
                saved = None
            if saved:
                out.append(f"✓ GRN {saved['GRN_SrNo']}: {r['Material']} {float(l['qty']):g} {r.get('Unit') or ''} "
                           f"(saved; HighRise also said: {exc})")
            else:
                out.append(f"✗ {r['Material']}: {exc}")
            continue
        out.append(f"✓ GRN {sr}: {r['Material']} {float(l['qty']):g} {r.get('Unit') or ''} into {store['Store']}")
    return f"HighRise GRN – PO {po['PO_SrNo']} ({po['Supplier']}), challan {ch_no}:\n" + "\n".join(out)


ACTIONS = {"grn": _grn}
