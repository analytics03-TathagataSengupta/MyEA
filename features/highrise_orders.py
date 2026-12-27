"""
Raise HighRise Purchase Orders from WhatsApp (owner, 27-Dec-2026: "do all tasks" -- PO and WO).

How Alcove raises a PO today (last 90 days: 533 POs, 1224 lines, six purchase executives):
an indent is approved (Requisition Approve); the purchase team runs Enquiry -> Quotation ->
Quotation Comparison, which the purchase head approves; that approval writes one rate-master row
(RateMaster_Detail, with supplier, rate, discount, tax scheme) per material. Raise PO then takes the
approved indents of that material and that rate row -- every PO line's rate equals its rate row's
Net_Rate and every rate row is used on exactly one PO -- and PO Browse "Approve" sends it into the
PO Approval workflow. So on WhatsApp the rate is never typed: it is the approved comparison's rate.

The bot does the same (highrise_writes_orders.create_po / send_po_for_approval):
  * highrise_po_ready (project, material, supplier): approved-comparison rates of the project not yet
    on a PO, and the approved indents still waiting for a PO for those materials;
  * highrise_prepare_po: rate_id + indent lines (qty optional, partial allowed), delivery date and
    place, valid-till, payment terms. Checked before the YES summary, and again on YES:
      - the asker's linked HighRise user (an EA: the Director's) holds the Raise PO page right
        (Purchase menu 78) and rights to the project, which is open and has started;
      - each rate row is from an approved Quotation Comparison of THIS project, unused, all one supplier;
      - each indent is this project's, Regular Purchase, approved, not on a PO, same material as its
        rate row, qty within what was approved;
      - state / GSTNs as the web fills them (checked on all 533 recent POs): the PO state is the
        supplier's registration in the project's state, else its only registration (several and none
        in the project's state = refused); company GSTN = Accounts Statewise_RegNos of the project's
        company in the project's state; party GSTN = the supplier's registration in the PO state;
      - terms: the ten T&C lines of the latest PO to this supplier in this project (else to this
        supplier anywhere, else HighRise's defaults), with the delivery line rewritten from the asked
        date and place and the payment line replaced only when payment terms are given; all shown.
  * after saving, when the project has a PO Approval workflow map and the user has the PO approve
    right (AdminTool right 14/51 for the project), the PO is sent into the workflow as the web does;
    without a map it is left UnApproved (sending would approve it outright).
No other charges (transport / loading), no TCS / TDS, brand 0 -- as on the recent POs.

Work Orders are NOT raised from WhatsApp: see PROMPT. A WO (HighriseContracting SP_WOGenerate /
SP_GenerateWorkOrder_withAI) needs choices the web asks a person for and that have no source in data:
WO title, WO type, TDS account, labour cess / insurance %, retention, payment-schedule template,
commencement / completion dates (often back-dated), the WO terms annexure, then per-line approval.
"""

import datetime as dt
import decimal
import re

import features
import highrise_direct
import highrise_writes_orders as hwo
import tasks
from features import highrise_indent as hi
from features import highrise_workflow as hw

NAME = "highrise_orders"
RAISE_PO_PAGE = (104, 78)          # AdminTool Menu_Master: Purchase - Raise PO
PO_APPROVE_RIGHT = (14, 51)        # FN_IsRightforUser(..., 14, 51, project): PO Browse approve
GUID = 504
MAX_LINES = 10
MAX_INDENTS = 20
MAX_LIST = 30
RATE_DAYS = 30                     # every PO line of the last 90 days used a rate at most 30 days old
DELIVERY_HEAD, PAYMENT_HEAD = 4, 3

PROMPT = ("- HighRise Purchase Order (PO) from WhatsApp, for people linked to a HighRise user with the Raise PO "
          "right: first highrise_po_ready (project, material / supplier words) lists the approved Quotation "
          "Comparison rates not yet on a PO (rate_id, supplier, rate, tax) and the approved indents waiting "
          "for a PO (requisition_id, qty). Then highrise_prepare_po with project_id, lines (rate_id, "
          "requisition_id, qty only for part of an indent), delivery_date, deliver_at (place), and optionally "
          "valid_till, payment_terms, remark. The rate is always the approved comparison's: never type a rate; if "
          "there is no approved rate, the comparison must be approved in HighRise first. Show the summary, YES "
          "first. The PO then goes into the PO Approval workflow.\n"
          "- HighRise Work Orders (WO) cannot be raised from WhatsApp yet (title, WO type, TDS account, cess, "
          "retention, payment schedule and terms are chosen on the HighRise website): say so; WO approvals "
          "are in highrise_inbox.")


def _q(sql, db="HighrisePurchase", limit=200):
    return highrise_direct.rows(sql, db, limit=limit)


def _ids(xs):
    return ",".join(str(int(x)) for x in xs) or "0"


def _num(v):
    return float(v or 0)


def _clean(text, n):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:n]


# ── who acts ────────────────────────────────────────────────────────────────
def _buyer(scope):
    me = hi._actor(scope)
    if not hi.has_page(me["user"], RAISE_PO_PAGE):
        raise tasks.ScopeError(f"HighRise user {me['user']} does not have the Raise PO right in HighRise.")
    return me


def _project(user, project_id):
    projs = hi._user_projects(user, project_id=int(project_id))
    if not projs:
        raise tasks.ScopeError(f"HighRise user {user} has no rights to project {project_id}, or it is completed / "
                               "not an Alcove project.")
    p = projs[0]
    if p.get("Startdt") and str(p["Startdt"])[:10] > dt.date.today().isoformat():
        raise tasks.ScopeError(f"{p['ProjNm']} starts on {str(p['Startdt'])[:10]}: no PO before the project start.")
    return p


def can_send(user, project_id):
    """AdminTool right 14/51 on the project: what SP_Web_POStatusUpdate itself checks."""
    u = re.sub(r"[^A-Za-z0-9._ -]", "", str(user))[:30]
    return bool(_q(f"""SELECT TOP 1 1 ok FROM AdminTool.dbo.aspnet_Users AU
                        JOIN AdminTool.dbo.aspnet_UsersInRoles AR ON AR.UserId = AU.UserId
                        JOIN AdminTool.dbo.User_Rights UR ON UR.RoleId = AR.RoleId AND UR.Right_Type = {PO_APPROVE_RIGHT[0]}
                             AND UR.Right_Id = {PO_APPROVE_RIGHT[1]} AND UR.[Right] = 1 AND UR.Ref_Id = {int(project_id)}
                       WHERE LTRIM(RTRIM(AU.UserName)) = '{u}' AND AU.GUID = {GUID}""", "AdminTool", 1))


def has_workflow(project_id):
    return bool(_q(f"""SELECT TOP 1 1 ok FROM H2KAdmin.dbo.process_token PT
                        JOIN H2KAdmin.dbo.Admin_config AC ON AC.GUID = {GUID} AND AC.Workflow = 1
                       WHERE PT.Process_Id = 81 AND PT.Project_Id = {int(project_id)}""", "H2KAdmin", 1))


# ── reads ───────────────────────────────────────────────────────────────────
def _rates(project_id, rate_ids=None, material="", supplier="", limit=MAX_LIST):
    """Approved Quotation Comparison rate rows of the project that no PO has used yet."""
    where = [f"RD.RMDetail_Date >= DATEADD(day, -{RATE_DAYS}, GETDATE())"]
    if rate_ids:
        where.append(f"RD.RMDetail_Id IN ({_ids(rate_ids)})")
    else:
        for w in hi._safe_words(material, 3):
            where.append(f"ML.Material_Name LIKE '%{w}%'")
        for w in hi._safe_words(supplier, 3):
            where.append(f"S.SuppNm LIKE '%{w}%'")
    return _q(f"""SELECT TOP {int(limit) + 1} RD.RMDetail_Id, RD.Material_Id, LTRIM(RTRIM(ML.Material_Name)) Material,
                         LTRIM(RTRIM(UC.Unit_Name)) Unit, RD.Supplier_Id, LTRIM(RTRIM(S.SuppNm)) Supplier,
                         RD.Net_Rate, ISNULL(RD.Discount, 0) Discount, ISNULL(NULLIF(RD.Conversion_Factor, 0), 1) ConvF,
                         ISNULL(RD.TaxScheme_id, 0) TaxScheme_id, LTRIM(RTRIM(TX.Tax_Scheme_Name)) TaxScheme,
                         ISNULL(TX.Tax1, 0) + ISNULL(TX.Tax2, 0) + ISNULL(TX.Tax3, 0) + ISNULL(TX.Tax4, 0)
                           + ISNULL(TX.Tax5, 0) + ISNULL(TX.Tax6, 0) + ISNULL(TX.Tax7, 0) + ISNULL(TX.Tax8, 0) TaxPct,
                         RD.RMDetail_Date, LTRIM(RTRIM(QD.Approved_By)) Approved_By
                    FROM HighrisePurchase.dbo.RateMaster_Detail RD
                    JOIN HighrisePurchase.dbo.QuotComp_Detail_Web QD
                         ON QD.QuotCompDetail_ID = RD.QuotCompDetail_ID AND QD.Is_Approved = 1
                    JOIN HighrisePurchase.dbo.Supplier S ON S.SuppNo = RD.Supplier_Id
                    JOIN HighriseEngineering.dbo.Material_Lib ML ON ML.Material_No = RD.Material_Id
                    LEFT JOIN HighriseEngineering.dbo.Unit_LIB UC ON UC.Unit_No = RD.Unit_Commercial
                    LEFT JOIN HighrisePurchase.dbo.Tax TX ON TX.Tax_Scheme_Id = RD.TaxScheme_id
                   WHERE ISNULL(RD.QuotCompDetail_ID, 0) > 0
                     AND EXISTS (SELECT 1 FROM HighrisePurchase.dbo.QuotComp_Header_Web QH
                                  WHERE QH.QuotComp_Id = QD.QuotComp_Id AND QH.Project_Id = {int(project_id)})
                     AND NOT EXISTS (SELECT 1 FROM HighrisePurchase.dbo.PO_Detail D WHERE D.RMDetail_Id = RD.RMDetail_Id)
                     AND {' AND '.join(where)}
                   ORDER BY RD.RMDetail_Id DESC""", limit=limit + 1)


def _ready(project_id, material_ids, req_ids=None, limit=60):
    """Approved indents of the project (Regular Purchase) not on any PO yet."""
    where = [f"R.Project_Id = {int(project_id)}", "R.Procurement_Mode_Id = 1", "R.ReqStatus_Id = 1",
             "R.PODetail_Id = 0", "R.Approved_Qty > 0", f"R.Material_Id IN ({_ids(material_ids)})"]
    if req_ids:
        where.append(f"R.Requisition_Id IN ({_ids(req_ids)})")
    return _q(f"""SELECT TOP {int(limit) + 1} R.Requisition_Id, R.ReqH_id, RH.ReqSr_no, R.Material_Id,
                         LTRIM(RTRIM(ML.Material_Name)) Material, LTRIM(RTRIM(UL.Unit_Name)) Unit, R.TaskNo,
                         LTRIM(RTRIM(T.TaskNm)) Task, R.Approved_Qty, R.Requirement_Date,
                         LTRIM(RTRIM(R.Specifications)) Spec, DATEDIFF(day, R.Approval_Date, GETDATE()) Days
                    FROM HighrisePurchase.dbo.Requisition R
                    JOIN HighrisePurchase.dbo.Requisition_Header RH ON RH.ReqH_id = R.ReqH_id
                    JOIN HighriseEngineering.dbo.Material_Lib ML ON ML.Material_No = R.Material_Id
                    LEFT JOIN HighriseEngineering.dbo.Unit_LIB UL ON UL.Unit_No = ML.Unit_Technical
                    LEFT JOIN HighriseEngineering.dbo.Task T ON T.TaskNo = R.TaskNo
                   WHERE {' AND '.join(where)}
                   ORDER BY R.Material_Id, R.Requisition_Id""", limit=limit + 1)


def _gst(project_id, supplier_id):
    """(state_id, company GSTN, party GSTN) as the web fills them; ScopeError when it cannot tell."""
    p = _q(f"""SELECT P.State_Id, P.Company_No,
                      (SELECT TOP 1 LTRIM(RTRIM(R.Reg_No)) FROM Accounts.dbo.Statewise_RegNos R
                        WHERE R.Ref_Type = 1 AND R.Ref_Id = P.Company_No AND R.State_Id = P.State_Id) Company_GSTN
                 FROM HighriseEngineering.dbo.Project P WHERE P.ProjNo = {int(project_id)}""", limit=1)
    regs = _q(f"""SELECT R.State_Id, LTRIM(RTRIM(ISNULL(R.Reg_No, ''))) Reg_No
                    FROM HighrisePurchase.dbo.Statewise_RegNos R WHERE R.Ref_Type = 1 AND R.Ref_Id = {int(supplier_id)}""",
              limit=20)
    if not p:
        raise tasks.ScopeError("Project not found in HighRise.")
    pstate = int(p[0].get("State_Id") or 0)
    here = [r for r in regs if int(r.get("State_Id") or 0) == pstate]
    pick = here[0] if here else (regs[0] if len(regs) == 1 else None)
    if not pick:
        raise tasks.ScopeError("The supplier has " + ("no state registration" if not regs else
                               "several state registrations and none in the project's state") +
                               " in HighRise; raise this PO on the website (the state must be chosen).")
    return int(pick["State_Id"]), p[0].get("Company_GSTN") or "", pick.get("Reg_No") or ""


def _terms(project_id, supplier_id):
    """[(header_id, head, text)] -- the latest PO's terms for this supplier here, else anywhere, else defaults."""
    for where in (f"PH.Supplier_Id = {int(supplier_id)} AND PH.Project_Id = {int(project_id)}",
                  f"PH.Supplier_Id = {int(supplier_id)}"):
        last = _q(f"""SELECT TOP 1 PH.PO_No FROM HighrisePurchase.dbo.PO_Header PH
                       WHERE {where} AND EXISTS (SELECT 1 FROM HighriseContracting.dbo.Remark_Detail RD
                                                  WHERE RD.[Type] = 5 AND RD.Ref_ID = PH.PO_No)
                       ORDER BY PH.PO_No DESC""", limit=1)
        if last:
            rows = _q(f"""SELECT RD.Header_ID, LTRIM(RTRIM(RM.Header_Name)) Head,
                                 CAST(RD.Description AS varchar(4000)) Text
                            FROM HighriseContracting.dbo.Remark_Detail RD
                            LEFT JOIN HighriseContracting.dbo.Remark_Master RM ON RM.Header_ID = RD.Header_ID
                           WHERE RD.[Type] = 5 AND RD.Ref_ID = {int(last[0]['PO_No'])}
                           ORDER BY RD.Sequence_No, RD.Header_ID""", "HighriseContracting", 30)
            if rows:
                return [(int(r["Header_ID"]), r.get("Head") or "", (r.get("Text") or "").strip()) for r in rows]
    rows = _q(f"""SELECT RM.Header_ID, LTRIM(RTRIM(RM.Header_Name)) Head, CAST(RM.Remark AS varchar(4000)) Text
                    FROM HighriseContracting.dbo.Remark_Master RM
                   WHERE RM.[Type] = 5 AND RM.GUID = {GUID} AND RM.Parent_ID = 2 AND ISNULL(RM.Status, 0) = 0
                   ORDER BY RM.Header_ID""", "HighriseContracting", 30)
    return [(int(r["Header_ID"]), r.get("Head") or "", (r.get("Text") or "").strip()) for r in rows]


def _set_terms(terms, delivery_date, deliver_at, payment_terms=""):
    out, seen = [], set()
    deliver = f"Material to be delivered by {delivery_date:%d/%m/%Y} at {deliver_at}"
    for hid, head, text in terms:
        if hid == DELIVERY_HEAD:
            text = deliver
        elif hid == PAYMENT_HEAD and payment_terms:
            text = payment_terms
        out.append((hid, head, text))
        seen.add(hid)
    if DELIVERY_HEAD not in seen:
        out.append((DELIVERY_HEAD, "Delivery Schedule :", deliver))
    if payment_terms and PAYMENT_HEAD not in seen:
        out.append((PAYMENT_HEAD, "Payment Terms :", payment_terms))
    return out


# ── checks ──────────────────────────────────────────────────────────────────
def _date(s, what, back=0, ahead=366):
    s = str(s or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            d = dt.datetime.strptime(s, fmt).date()
            break
        except ValueError:
            continue
    else:
        raise tasks.ScopeError(f"{what} “{s}”: give it as YYYY-MM-DD.")
    today = dt.date.today()
    if d < today - dt.timedelta(days=back) or d > today + dt.timedelta(days=ahead):
        raise tasks.ScopeError(f"{what} {d:%d-%b-%Y} is out of range.")
    return d


def _qty(v):
    try:
        q = decimal.Decimal(str(v).replace(",", "").strip())
    except (decimal.InvalidOperation, ValueError):
        raise tasks.ScopeError(f"Quantity “{v}” is not a number.") from None
    if q <= 0:
        raise tasks.ScopeError("Quantity must be more than 0.")
    return q.quantize(decimal.Decimal("0.0001"))


def _args(args):
    """Validate the asker's input; returns a plain dict (stored with the proposal, re-checked on YES)."""
    try:
        pid = int(args.get("project_id"))
    except (TypeError, ValueError):
        raise tasks.ScopeError("Which project? List with highrise_po_ready first.") from None
    raw = args.get("lines") or []
    if not isinstance(raw, list) or not raw:
        raise tasks.ScopeError("Which indents? Give lines with rate_id and requisition_id from highrise_po_ready.")
    if len(raw) > MAX_INDENTS:
        raise tasks.ScopeError(f"At most {MAX_INDENTS} indents in one PO from WhatsApp.")
    lines = []
    for x in raw:
        try:
            rate, req = int(x.get("rate_id")), int(x.get("requisition_id"))
        except (TypeError, ValueError, AttributeError):
            raise tasks.ScopeError("Each line needs rate_id and requisition_id from highrise_po_ready.") from None
        q = x.get("qty")
        lines.append({"rate_id": rate, "requisition_id": req, "qty": None if q in (None, "") else str(_qty(q))})
    if len({l["requisition_id"] for l in lines}) != len(lines):
        raise tasks.ScopeError("An indent appears twice.")
    if len({l["rate_id"] for l in lines}) > MAX_LINES:
        raise tasks.ScopeError(f"At most {MAX_LINES} PO lines (rates) in one go.")
    deliver_at = _clean(args.get("deliver_at"), 200)
    if not deliver_at:
        raise tasks.ScopeError("Where is it to be delivered (site / address)? Give deliver_at.")
    delivery = _date(args.get("delivery_date"), "Delivery date")
    valid = (_date(args.get("valid_till"), "Valid till", ahead=731) if args.get("valid_till")
             else dt.date.today() + dt.timedelta(days=120))
    if valid < dt.date.today():
        raise tasks.ScopeError("Valid till must be today or later.")
    return {"project_id": pid, "lines": lines, "deliver_at": deliver_at, "delivery_date": delivery.isoformat(),
            "valid_till": valid.isoformat(), "payment_terms": _clean(args.get("payment_terms"), 500),
            "remark": _clean(args.get("remark"), 300)}


def _check(user, a):
    """Everything the web would let through, from live data; returns the plan for the summary and the write."""
    proj = _project(user, a["project_id"])
    rates = {int(r["RMDetail_Id"]): r for r in _rates(a["project_id"], rate_ids=[l["rate_id"] for l in a["lines"]],
                                                       limit=MAX_LINES * 2)}
    for l in a["lines"]:
        if l["rate_id"] not in rates:
            raise tasks.ScopeError(f"Rate {l['rate_id']} is not an approved Quotation Comparison rate of "
                                   f"{proj['ProjNm']} waiting for a PO (used already, or another project).")
    suppliers = {int(r["Supplier_Id"]) for r in rates.values()}
    if len(suppliers) != 1:
        raise tasks.ScopeError("One PO is for one supplier: these rates are from different suppliers.")
    for r in rates.values():
        if _num(r["Net_Rate"]) <= 0 or not int(r["TaxScheme_id"] or 0):
            raise tasks.ScopeError(f"{r['Material']}: the rate has no price or no tax scheme; HighRise refuses it.")
    reqs = {int(r["Requisition_Id"]): r for r in _ready(a["project_id"], {int(r["Material_Id"]) for r in rates.values()},
                                                         req_ids=[l["requisition_id"] for l in a["lines"]])}
    groups = {}
    for l in a["lines"]:
        r, rate = reqs.get(l["requisition_id"]), rates[l["rate_id"]]
        if not r:
            raise tasks.ScopeError(f"Indent line {l['requisition_id']} is not an approved indent of {proj['ProjNm']} "
                                   "waiting for a PO.")
        if int(r["Material_Id"]) != int(rate["Material_Id"]):
            raise tasks.ScopeError(f"Indent line {l['requisition_id']} is {r['Material']}, but rate {l['rate_id']} is "
                                   f"for {rate['Material']}.")
        q = decimal.Decimal(l["qty"]) if l["qty"] else _qty(r["Approved_Qty"])
        if float(q) > _num(r["Approved_Qty"]) + 1e-9:
            raise tasks.ScopeError(f"Indent {r['ReqSr_no']} ({r['Material']}): only {_num(r['Approved_Qty']):g} approved.")
        groups.setdefault(l["rate_id"], []).append((r, q))
    sid = suppliers.pop()
    state, cgst, pgst = _gst(a["project_id"], sid)
    plan_lines, basic, tax = [], 0.0, 0.0
    for i, (rid, items) in enumerate(groups.items(), 1):
        rate = rates[rid]
        total = sum((q for _, q in items), decimal.Decimal(0))
        amt = float(total) / _num(rate["ConvF"]) * _num(rate["Net_Rate"]) * (1 - _num(rate["Discount"]) / 100)
        basic += amt
        tax += amt * _num(rate["TaxPct"]) / 100
        spec = next((r.get("Spec") for r, _ in items if r.get("Spec")), "") or ""
        plan_lines.append({"srno": i, "material_id": int(rate["Material_Id"]), "rate": str(rate["Net_Rate"]),
                           "discount": str(rate["Discount"]), "rmdetail_id": rid, "spec": spec[:2000],
                           "reqs": [(int(r["Requisition_Id"]), str(q)) for r, q in items],
                           "_rate": rate, "_items": items, "_amount": amt, "_total": total})
    terms = _set_terms(_terms(a["project_id"], sid), dt.date.fromisoformat(a["delivery_date"]), a["deliver_at"],
                       a["payment_terms"])
    any_rate = next(iter(rates.values()))
    return {"project": proj, "supplier_id": sid, "supplier": any_rate["Supplier"], "state_id": state,
            "company_gstn": cgst, "party_gstn": pgst, "lines": plan_lines, "basic": basic, "tax": tax, "terms": terms}


# ── tools ───────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "highrise_po_ready",
     "description": "For a HighRise Purchase Order: the asker's projects, or for one project the approved Quotation "
                    "Comparison rates not yet on a PO (rate_id, supplier, material, rate, discount, tax scheme) and the "
                    "approved indents waiting for a PO for those materials (requisition_id, indent no, qty, task, "
                    "required by). Needs the Raise PO right in HighRise.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "Part of the project name, or its id."},
         "material": {"type": "string", "description": "Words of the material name."},
         "supplier": {"type": "string", "description": "Words of the supplier name."}}},
     "who": hw.identities},
    {"name": "highrise_prepare_po",
     "description": "Prepare a HighRise PO from highrise_po_ready: one supplier, lines pairing a rate_id with a "
                    "requisition_id (qty only for part of an indent), delivery date and place. Shows the summary "
                    "with terms and amount; saved in HighRise and sent for PO approval only after the asker's YES.",
     "input_schema": {"type": "object", "properties": {
         "project_id": {"type": "integer"},
         "lines": {"type": "array", "items": {"type": "object", "properties": {
             "rate_id": {"type": "integer"}, "requisition_id": {"type": "integer"},
             "qty": {"type": "number", "description": "Only when ordering part of the indent."}},
             "required": ["rate_id", "requisition_id"]}},
         "delivery_date": {"type": "string", "description": "YYYY-MM-DD"},
         "deliver_at": {"type": "string", "description": "Delivery place, e.g. 'Serampore site' or 'H.O. 3rd floor'."},
         "valid_till": {"type": "string", "description": "YYYY-MM-DD; default 120 days."},
         "payment_terms": {"type": "string", "description": "Only to change the payment line of the terms."},
         "remark": {"type": "string", "description": "Internal remark, e.g. the tower / block."}},
         "required": ["project_id", "lines", "delivery_date", "deliver_at"]},
     "who": hw.identities},
]


def _show_rate(r):
    d = {"rate_id": r["RMDetail_Id"], "supplier": r["Supplier"], "material": r["Material"], "unit": r.get("Unit"),
         "rate": _num(r["Net_Rate"]), "discount_pct": _num(r["Discount"]) or None, "tax": r.get("TaxScheme"),
         "approved_by": r.get("Approved_By"), "rate_date": str(r.get("RMDetail_Date") or "")[:10]}
    return {k: v for k, v in d.items() if v not in (None, "")}


def _show_req(r):
    d = {"requisition_id": r["Requisition_Id"], "indent_no": r["ReqSr_no"], "material": r["Material"],
         "unit": r.get("Unit"), "approved_qty": round(_num(r["Approved_Qty"]), 3), "task": r.get("Task"),
         "required_by": str(r.get("Requirement_Date") or "")[:10], "spec": r.get("Spec"),
         "days_since_approval": r.get("Days")}
    return {k: v for k, v in d.items() if v not in (None, "")}


def _summary(me, a, plan):
    rows = []
    for l in plan["lines"]:
        rate = l["_rate"]
        disc = f" less {_num(rate['Discount']):g}%" if _num(rate["Discount"]) else ""
        rows.append(f"• {rate['Material']} – {float(l['_total']):g} {rate.get('Unit') or ''} @ {_num(rate['Net_Rate']):g}"
                    f"{disc} + {rate.get('TaxScheme') or 'tax'} = ₹{l['_amount']:,.2f} before tax\n  indents: " +
                    ", ".join(f"{r['ReqSr_no']} ({float(q):g})" for r, q in l["_items"]))
    who = me["user"] + (f" for {me['for']}" if me["for"] else "")
    send = (" It then goes into the PO Approval workflow." if has_workflow(a["project_id"]) else
            " This project has no PO approval workflow in HighRise: it will stay UnApproved for PO Browse.")
    terms = "\n".join(f"  {i}. {(h or '').rstrip(' :')}: {t[:160]}" for i, (_, h, t) in enumerate(plan["terms"], 1))
    return (f"HighRise: RAISE PO in {plan['project']['ProjNm']} to {plan['supplier']}, as {who}\n" + "\n".join(rows) +
            f"\nTotal ≈ ₹{plan['basic']:,.2f} + tax ≈ ₹{plan['tax']:,.2f} (HighRise computes the exact GST)"
            f"\nDelivery: {dt.date.fromisoformat(a['delivery_date']):%d-%b-%Y} at {a['deliver_at']}; valid till "
            f"{dt.date.fromisoformat(a['valid_till']):%d-%b-%Y}" + (f"\nRemark: {a['remark']}" if a["remark"] else "") +
            f"\nTerms:\n{terms}\n{send}\nReply YES to save it in HighRise (live), NO to cancel.")


def run(scope, phone, name, args, state):
    hw._require_configured()
    me = _buyer(scope)
    if name == "highrise_po_ready":
        proj = str(args.get("project") or "").strip()
        pid = int(proj) if proj.isdigit() else 0
        projs = hi._user_projects(me["user"], project="" if pid else proj, project_id=pid)
        if not projs:
            raise tasks.ScopeError(f"No open Alcove project{' like “%s”' % proj if proj else ''} that HighRise user "
                                   f"{me['user']} has rights to.")
        if len(projs) > 1:
            return {"highrise_user": me["user"], "note": "Pick one project.",
                    "projects": [{"project_id": p["ProjNo"], "project": p["ProjNm"]} for p in projs[:60]]}
        p = projs[0]
        rates = _rates(p["ProjNo"], material=args.get("material") or "", supplier=args.get("supplier") or "")
        out = {"highrise_user": me["user"], "project_id": p["ProjNo"], "project": p["ProjNm"],
               "rates": [_show_rate(r) for r in rates[:MAX_LIST]], "more_rates": len(rates) > MAX_LIST}
        if not rates:
            out["note"] = ("No approved Quotation Comparison rate of this project is waiting for a PO. The rate comes "
                           "only from an approved comparison in HighRise; it cannot be typed on WhatsApp.")
            return out
        reqs = _ready(p["ProjNo"], {int(r["Material_Id"]) for r in rates[:MAX_LIST]})
        out["indents"] = [_show_req(r) for r in reqs[:60]]
        out["more_indents"] = len(reqs) > 60
        out["note"] = ("Pair each indent with the rate_id of its material (one supplier per PO)."
                       if reqs else "No approved indent of these materials is waiting for a PO.")
        return out
    if name == "highrise_prepare_po":
        a = _args(args)
        plan = _check(me["user"], a)
        m = scope.me or {}
        params = {**a, "uid": me["uid"], "by": m.get("name") or "", "code": m.get("emp_code") or ""}
        return features.propose(phone, NAME, "po", params, _summary(me, a, plan), m)
    raise tasks.ScopeError("Unknown HighRise PO request.")


# ── the confirmed write ─────────────────────────────────────────────────────
def _po(params, actor, phone):
    hw._require_configured()
    scope = tasks.Scope(actor, [actor.get("emp_code")]) if isinstance(actor, dict) else None
    me = next((i for i in (hw.identities(scope) if scope else []) if i["uid"] == int(params.get("uid") or 0)), None)
    if not me:
        return "HighRise: PO not saved: you are no longer linked to that HighRise user."
    if not hi.has_page(me["user"], RAISE_PO_PAGE):
        return f"HighRise: PO not saved: {me['user']} no longer has the Raise PO right."
    a = {k: params.get(k) for k in ("project_id", "lines", "deliver_at", "delivery_date", "valid_till",
                                    "payment_terms", "remark")}
    try:
        plan = _check(me["user"], a)
    except tasks.ScopeError as exc:
        return f"HighRise: PO not saved: {exc}"
    tag = f"[WhatsApp: {params.get('by') or ''} {params.get('code') or ''}" + \
          (f" for {me['for']}" if me["for"] else "") + "]"
    pid = int(a["project_id"])
    try:
        po_no, sr = hwo.create_po(pid, plan["supplier_id"], plan["state_id"], plan["company_gstn"], plan["party_gstn"],
                                  dt.date.fromisoformat(a["valid_till"]), dt.date.fromisoformat(a["delivery_date"]),
                                  ((a.get("remark") or "") + " " + tag).strip(), me["user"],
                                  [{k: v for k, v in l.items() if not k.startswith("_")} for l in plan["lines"]],
                                  [(h, t) for h, _, t in plan["terms"]], guid=GUID)
    except highrise_direct.HighRiseError as exc:
        return f"HighRise: PO not saved: {exc}"
    saved = _q(f"""SELECT D.PODetail_Id FROM HighrisePurchase.dbo.PO_Header PH
                    JOIN HighrisePurchase.dbo.PO_Detail D ON D.PO_No = PH.PO_No
                   WHERE PH.PO_No = {int(po_no)} AND PH.Project_Id = {pid} AND PH.Supplier_Id = {int(plan['supplier_id'])}""")
    if not saved:
        return f"HighRise: the PO was not saved (HighRise rolled it back; nothing found for PO {po_no})."
    head = f"✓ HighRise PO {sr} (id {po_no}) saved in {plan['project']['ProjNm']} to {plan['supplier']}, UnApproved."
    if not has_workflow(pid):
        return head + " This project has no PO approval workflow: approve it in PO Browse."
    if not can_send(me["user"], pid):
        return head + f" {me['user']} has no PO approve right here, so it was not sent into the workflow."
    try:
        hwo.send_po_for_approval(po_no, [r["PODetail_Id"] for r in saved], me["user"], remark=tag)
    except highrise_direct.HighRiseError as exc:
        return head + f" Sending it for approval failed: {exc}. Send it from PO Browse."
    tok = _q(f"SELECT PO_Status, Token_Id FROM HighrisePurchase.dbo.PO_Header WHERE PO_No = {int(po_no)}", limit=1)
    if tok and int(tok[0].get("Token_Id") or 0):
        return head[:-len(", UnApproved.")] + ", and sent into the PO Approval workflow (highrise_inbox)."
    return head + " HighRise did not open a workflow item for it; check PO Browse."


ACTIONS = {"po": _po}
