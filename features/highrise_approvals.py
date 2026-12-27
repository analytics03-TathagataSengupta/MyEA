"""
HighRise approvals that happen outside the workflow inbox (owner, 27-Dec-2026 "do").

What was studied (read-only, 27-Dec-2026) and what is built:

  RA Bill Approve (Contracting, RaBillApprove.aspx, AdminTool menu 292, Right_Type 106) -- BUILT.
    Used daily at Alcove: 747 approvals in the last 90 days (lakhbir, atriz.roy,
    subham.bhuwania, milon.paul, wrick, bholanath ...), no workflow token on any RA bill.
    The page runs HighriseContracting.dbo.sp_WebApproveRABill, which calls SP_RABill_Approve:
    it posts the RA bill voucher(s) in Accounts and marks the bill approved.
    The bot (highrise_writes_approvals.approve_ra_bill) passes the bill's own stored amounts,
    contractor bill no and actual date, as the page does (they matched in all 490 approvals of
    the last 60 days). Before the YES summary, and again on YES, it checks:
      * the asker is linked to a HighRise user (an EA: the Director's), who holds the
        "Approve RA Bill" page right (106 / 292) and the RAbill Approve process right (14 / 38)
        -- Administrator has every right;
      * that user has rights to the bill's project (Alcove, not completed);
      * the RA bill is not deleted, not approved, not in a workflow token, has its work
        completion entries and the contractor's account link for the project.
    Everything else (accounts links, tax, accounting year lock, bill-no checks) is HighRise's own
    check inside the procedure; its refusal text is shown as it is.

  GRN Approve (AdminTool process 220) -- NOT BUILT: unused at Alcove. Every Alcove project has
    Purchase_Config.GRN_Approval = 0 (GRNs are approved on save), no GRN has ever been in the
    unapproved states 7 / 8, and no GRN carries an approval date. The Site module has no
    GRN Approve page either.
  Purchase Bill Approve (Purchase, PurchaseBillApprove.aspx, menu 87) -- NOT BUILT, although it
    is used daily (1,140 approvals in 90 days): before HighrisePurchase.dbo.SP_Web_PurchaseBillApprove
    the page saves the bill with SP_PurchaseBill_Update using an amount, round-off (Others1) and
    due date its own code recomputes (in 138 of 325 bills approved in the last 20 days the amount
    differed from the saved one). That logic is in the web app, not in a procedure, so it cannot
    be done faithfully from here.
  Task Estimate Approval (Engineering, menu 1748, SP_TaskEstimateApprove) -- NOT BUILT: never used
    at Alcove (no Task_Trail "Task Estimate Approval" row ever; every Alcove task is in
    EstimateLock_Status 0). WBS budget approval (Sp_Web_WBSBudgetTrans_Approve): no Alcove budget
    transaction pending since 2024 (they are approved as they are made).
"""

import re

import features
import highrise_direct
import highrise_writes_approvals as hwa
import tasks
from features import highrise_indent as hi
from features import highrise_workflow as hw

NAME = "highrise_approvals"
CON = "HighriseContracting"
RA_PAGE = (106, 292)            # AdminTool Menu_Master: Contracting - Approve RA Bill
RA_PROCESS = (14, 38)           # AdminTool process right: RAbill Approve
MAX_LIST = 30
MAX_BATCH = 10

PROMPT = ("- HighRise RA Bill Approve (contractor running bills; needs the Approve RA Bill right in HighRise): "
          "highrise_ra_bills_to_approve (project, contractor, days) lists unapproved RA bills with ra_bill_id, "
          "WO / bill no, contractor, amounts; highrise_prepare_ra_bill_approval with up to 10 ra_bill_ids from that "
          "list (remark optional). Approving posts the RA bill voucher in Accounts. Show the summary, ask for YES; "
          "nothing changes until they say yes. Never guess an id: list first.\n"
          "- Not available from WhatsApp (say so plainly if asked): Purchase Bill Approve (the HighRise page "
          "recalculates the bill before approving: use the website), GRN Approve and Task Estimate Approval "
          "(not used at Alcove).")


def _q(sql, limit=60):
    return highrise_direct.rows(sql, CON, limit=limit)


def _num(v):
    return float(v or 0)


def _rs(v):
    return f"₹{_num(v):,.2f}"


def _approver(scope):
    me = hi._actor(scope)
    if not (hi.has_page(me["user"], RA_PAGE) and hi.has_page(me["user"], RA_PROCESS)):
        raise tasks.ScopeError(f"HighRise user {me['user']} does not have the Approve RA Bill right in HighRise.")
    return me


def _pending(project_ids, bill_ids=None, contractor="", days=120, limit=MAX_LIST):
    """Unapproved, not deleted RA bills in these projects, with what the approval needs."""
    where = [f"R.Proj_No IN ({','.join(str(int(p)) for p in project_ids) or '0'})",
             "ISNULL(R.Is_Approved, 0) = 0", "ISNULL(R.Status, 0) = 0", "P.GUID = 504"]
    if bill_ids:
        where.append(f"R.RA_BillNo IN ({','.join(str(int(x)) for x in bill_ids)})")
    else:
        where.append(f"ISNULL(R.Entry_Date, R.[Date]) >= DATEADD(day, -{int(days)}, GETDATE())")
        words = hi._safe_words(contractor, 3)
        mid = [w for w in words if w.isdigit()]
        names = " AND ".join(f"C.ContNm LIKE '%{w}%'" for w in words if not w.isdigit())
        if words:
            where.append("(" + " OR ".join(([names] if names else []) + [f"R.Cont_No = {int(w)}" for w in mid]) + ")")
    return _q(f"""SELECT TOP {int(limit) + 1} R.RA_BillNo, R.RABill_SrNo, R.Proj_No, LTRIM(RTRIM(P.ProjNm)) Project,
                         R.WO_No, W.WO_SrNo, R.Cont_No, LTRIM(RTRIM(C.ContNm)) Contractor, R.Bill_no, R.[Date] BillDate,
                         R.Actual_Date, R.Tot_amt, R.Ret_Amt, R.TDS_Amt, R.Advance_Recovery, R.Debits, R.Credits,
                         R.Mat_Amt, R.Others, R.Service_Tax, R.WCT_Amt, R.Service_Tax_Receiver,
                         LTRIM(RTRIM(R.Remark)) Remark, ISNULL(R.Token_id, 0) Token_id,
                         LTRIM(RTRIM(R.User_Name)) EnteredBy, DATEDIFF(day, ISNULL(R.Entry_Date, R.[Date]), GETDATE()) Days,
                         (SELECT COUNT(*) FROM HighriseContracting.dbo.Work_Completion WC
                           WHERE WC.RABill_Id = R.RA_BillNo) WCs,
                         ISNULL((SELECT TOP 1 AL.Cr_Account_No FROM HighriseContracting.dbo.Account_Linkages AL
                                  WHERE AL.[Type] = 2 AND AL.Reference = R.Cont_No AND AL.Proj_No = R.Proj_No), 0) CrAc
                    FROM HighriseContracting.dbo.RA_Bills R
                    JOIN HighriseEngineering.dbo.Project P ON P.ProjNo = R.Proj_No
                    LEFT JOIN HighriseContracting.dbo.WO_Header W ON W.WO_No = R.WO_No
                    LEFT JOIN HighriseContracting.dbo.Contractor C ON C.ContNo = R.Cont_No
                   WHERE {' AND '.join(where)}
                   ORDER BY R.Entry_Date""", limit=limit + 1)


def _blocked(r):
    if int(r.get("Token_id") or 0) > 0:
        return "it is in a HighRise workflow: act on it from highrise_inbox"
    if not int(r.get("WCs") or 0):
        return "no work completion entry is linked to it"
    if not int(r.get("CrAc") or 0):
        return "the contractor's account is not linked for this project in HighRise"
    return ""


def _show(r):
    d = {"ra_bill_id": r["RA_BillNo"], "ra_bill_no": r.get("RABill_SrNo"), "wo_no": r.get("WO_SrNo"),
         "project": r["Project"], "contractor": r.get("Contractor"), "bill_no": (r.get("Bill_no") or "").strip() or None,
         "bill_date": str(r.get("BillDate") or "")[:10] or None, "total": round(_num(r["Tot_amt"]), 2),
         "retention": round(_num(r.get("Ret_Amt")), 2) or None, "tds": round(_num(r.get("TDS_Amt")), 2) or None,
         "advance_recovery": round(_num(r.get("Advance_Recovery")), 2) or None,
         "debits": round(_num(r.get("Debits")), 2) or None, "credits": round(_num(r.get("Credits")), 2) or None,
         "entered_by": r.get("EnteredBy"), "days_waiting": r.get("Days"), "blocked": _blocked(r) or None}
    return {k: v for k, v in d.items() if v not in (None, "")}


def _check(user, bill_ids):
    """[row] for these RA bill ids, all approvable by `user`; raises ScopeError."""
    pids = [p["ProjNo"] for p in hi._user_projects(user)]
    rows = {int(r["RA_BillNo"]): r for r in _pending(pids, bill_ids=bill_ids, limit=MAX_BATCH)}
    out = []
    for bid in bill_ids:
        r = rows.get(bid)
        if not r:
            raise tasks.ScopeError(f"RA bill id {bid} is not waiting for approval in a project {user} has rights to "
                                   "(already approved, deleted, or not found).")
        why = _blocked(r)
        if why:
            raise tasks.ScopeError(f"RA bill {r['RABill_SrNo']} of WO {r.get('WO_SrNo')} ({r.get('Contractor')}): "
                                   f"cannot approve: {why}.")
        out.append(r)
    return out


def _line(r):
    extra = [f"{k} {_rs(r.get(c))}" for k, c in (("retention", "Ret_Amt"), ("TDS", "TDS_Amt"),
                                                  ("advance recovery", "Advance_Recovery"),
                                                  ("debits", "Debits"), ("credits", "Credits")) if _num(r.get(c))]
    return (f"• RA bill {r['RABill_SrNo']} of WO {r.get('WO_SrNo')} – {r['Project']} – {r.get('Contractor')}\n"
            f"  bill {(r.get('Bill_no') or '').strip() or '-'} dated {str(r.get('BillDate') or '')[:10]}: "
            f"total {_rs(r['Tot_amt'])}" + (f" ({', '.join(extra)})" if extra else "") +
            f"\n  entered by {r.get('EnteredBy')}, {r.get('Days')} day(s) ago")


# ── tools ───────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "highrise_ra_bills_to_approve",
     "description": "HighRise RA bills (contractor running bills) waiting for Approve RA Bill in the projects the "
                    "asker's HighRise user has rights to (needs the Approve RA Bill right): ra_bill_id, RA bill no, "
                    "WO no, project, contractor, contractor bill no and date, total, retention, TDS, entered by, "
                    "days waiting, and why one cannot be approved.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "Part of the project name."},
         "contractor": {"type": "string", "description": "Words of the contractor name, or its id."},
         "days": {"type": "integer", "description": "Entered in the last N days (default 120)."}}},
     "who": hw.identities},
    {"name": "highrise_prepare_ra_bill_approval",
     "description": "Prepare Approve RA Bill for up to 10 HighRise RA bills (ra_bill_id from "
                    "highrise_ra_bills_to_approve). Approving posts the voucher in Accounts. YES first.",
     "input_schema": {"type": "object", "properties": {
         "ra_bill_ids": {"type": "array", "items": {"type": "integer"}},
         "remark": {"type": "string"}},
         "required": ["ra_bill_ids"]},
     "who": hw.identities},
]


def _ids(args):
    out = []
    for x in args.get("ra_bill_ids") or []:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    if not out:
        raise tasks.ScopeError("Which RA bills? List them with highrise_ra_bills_to_approve first.")
    if len(out) > MAX_BATCH or len(set(out)) != len(out):
        raise tasks.ScopeError(f"Up to {MAX_BATCH} different RA bills at a time.")
    return out


def run(scope, phone, name, args, state):
    hw._require_configured()
    if name == "highrise_ra_bills_to_approve":
        me = _approver(scope)
        projs = hi._user_projects(me["user"], project=args.get("project") or "")
        if not projs:
            raise tasks.ScopeError(f"No open project like “{args.get('project')}” that {me['user']} has rights to.")
        try:
            days = max(1, min(int(args.get("days") or 120), 3650))
        except (TypeError, ValueError):
            days = 120
        rows = _pending([p["ProjNo"] for p in projs], contractor=args.get("contractor") or "", days=days)
        return {"highrise_user": me["user"], "count": min(len(rows), MAX_LIST), "more": len(rows) > MAX_LIST,
                "ra_bills": [_show(r) for r in rows[:MAX_LIST]],
                "note": f"Entered in the last {days} days, oldest first. Use ra_bill_id to approve."}
    if name == "highrise_prepare_ra_bill_approval":
        me = _approver(scope)
        ids = _ids(args)
        checked = _check(me["user"], ids)
        remark = re.sub(r"\s+", " ", str(args.get("remark") or "")).strip()[:150]
        who = me["user"] + (f" for {me['for']}" if me["for"] else "")
        total = sum(_num(r["Tot_amt"]) for r in checked)
        summary = (f"HighRise: APPROVE RA BILL {len(checked)} bill(s), total {_rs(total)}, as {who}\n" +
                   "\n".join(_line(r) for r in checked) + (f"\nRemark: {remark}" if remark else "") +
                   "\nApproving posts each RA bill voucher in Accounts (as on the website)."
                   "\nReply YES to approve in HighRise (live), NO to cancel.")
        m = scope.me or {}
        params = {"ids": [int(r["RA_BillNo"]) for r in checked], "remark": remark, "uid": me["uid"],
                  "by": m.get("name") or "", "code": m.get("emp_code") or ""}
        return features.propose(phone, NAME, "approve_ra", params, summary, m)
    raise tasks.ScopeError("Unknown HighRise approval request.")


# ── the confirmed write ─────────────────────────────────────────────────────
def _approve_ra(params, actor, phone):
    hw._require_configured()
    scope = tasks.Scope(actor, [actor.get("emp_code")]) if isinstance(actor, dict) else None
    me = next((i for i in (hw.identities(scope) if scope else []) if i["uid"] == int(params.get("uid") or 0)), None)
    if not me:
        return "HighRise: not approved: you are no longer linked to that HighRise user."
    if not (hi.has_page(me["user"], RA_PAGE) and hi.has_page(me["user"], RA_PROCESS)):
        return f"HighRise: not approved: {me['user']} no longer has the Approve RA Bill right."
    tag = f"[WhatsApp: {params.get('by') or ''} {params.get('code') or ''}" + \
          (f" for {me['for']}" if me["for"] else "") + "]"
    out = []
    for bid in params.get("ids") or []:
        try:
            (r,) = _check(me["user"], [int(bid)])
        except tasks.ScopeError as exc:
            out.append(f"✗ {bid}: {exc}")
            continue
        label = f"RA bill {r['RABill_SrNo']} of WO {r.get('WO_SrNo')} ({r.get('Contractor')})"
        base = (params.get("remark") or (r.get("Remark") or "").strip())[:255 - len(tag) - 1]
        try:
            vno, _vid = hwa.approve_ra_bill(
                int(r["RA_BillNo"]), int(r["Proj_No"]), int(r["Cont_No"]), r.get("Others"), r.get("Service_Tax"),
                r.get("WCT_Amt"), r.get("Service_Tax_Receiver"), r.get("Bill_no") or "", r.get("Actual_Date"),
                me["user"], remark=(base + " " + tag).strip())
        except highrise_direct.HighRiseError as exc:
            out.append(f"✗ {label}: {exc}")
            continue
        out.append(f"✓ {label}: {_rs(r['Tot_amt'])} approved" + (f"; voucher {vno}" if vno else ""))
    return "HighRise Approve RA Bill:\n" + "\n".join(out)


ACTIONS = {"approve_ra": _approve_ra}
