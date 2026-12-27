"""
HighRise approvals outside the workflow inbox -- the fixed writes (owner, 27-Dec-2026 "do").

One write only, and it runs only from a YES-confirmed features/highrise_approvals action:

  approve_ra_bill()  RA Bill Approve, as the web Contracting page RaBillApprove.aspx
                     (AdminTool menu 292, Right_Type 106): ONE fixed EXEC of
                     HighriseContracting.dbo.sp_WebApproveRABill, the procedure the page runs
                     (its audit-trail text "Approved RA_bill - (WONo/RABill No)" is what every
                     approval at Alcove leaves). It re-checks the bill is unapproved, the
                     contractor's account link, the bill-no length / duplicates, then calls
                     SP_RABill_Approve (work completion present, not already approved, workflow
                     state, accounts / tax links, accounting year lock), which posts the RA bill
                     voucher(s) in Accounts in its own transaction and marks the bill approved.
                     No workflow token is opened (RA bills at Alcove carry Token_id 0).
                     The amounts the page passes (Others, Service Tax, WCT, ST receiver), the
                     contractor bill no and the actual date are the bill's own stored values --
                     at Alcove they matched the stored values in all 490 approvals of the last
                     60 days -- so the bot passes exactly those, read just before the call.

Not built (see features/highrise_approvals.py): GRN Approve (unused at Alcove), Purchase Bill
Approve (the web page recomputes the bill amount, round-off and due date in its own code and
saves them with SP_PurchaseBill_Update before approving -- no faithful procedure-only path),
Task Estimate Approval / WBS budget approval (unused at Alcove).

Statement and typed parameters only; no SQL is built from text here.
"""

import datetime as _dt
import decimal

import highrise_direct
from highrise_direct import HighRiseError

_APPROVE_RA_BILL = ("SET NOCOUNT ON; DECLARE @err bit = 0, @msg nvarchar(1000) = '', @vno varchar(20) = '', "
                    "@vid int = 0; "
                    "EXEC HighriseContracting.dbo.sp_WebApproveRABill @Ref = %d, @Type = 2, @projno = %d, "
                    "@BillId = %d, @Oth = %s, @STax = %s, @VATAmt = %s, @STReceiver = %s, @Remark = %s, "
                    "@IsError = @err OUTPUT, @ErrorMessage = @msg OUTPUT, @UserName = %s, @VNo = @vno OUTPUT, "
                    "@Voucher_Id = @vid OUTPUT, @Bill_No = %s, @Actual_Date = %s; "
                    "SELECT @err AS IsError, @msg AS ErrorMessage, @vno AS VNo, @vid AS Voucher_Id;")


def _money(v):
    return decimal.Decimal(str(v or 0)).quantize(decimal.Decimal("0.01"))


def approve_ra_bill(bill_id, project_id, contractor_id, others, service_tax, wct_amt, st_receiver,
                    bill_no, actual_date, user_name, remark=""):
    """Approve one RA bill as RaBillApprove.aspx does; returns (voucher no text, voucher id).
    Amounts, bill no and actual date must be the bill's stored values (read just before)."""
    user = str(user_name or "").strip()[:30]
    if not user:
        raise HighRiseError("No HighRise user to act as.")
    if int(bill_id) <= 0 or int(project_id) <= 0 or int(contractor_id) <= 0:
        raise HighRiseError("RA bill, project and contractor are needed.")
    if isinstance(actual_date, str) and actual_date:
        actual_date = _dt.datetime.fromisoformat(actual_date[:19])
    elif isinstance(actual_date, _dt.date) and not isinstance(actual_date, _dt.datetime):
        actual_date = _dt.datetime.combine(actual_date, _dt.time())
    params = (int(contractor_id), int(project_id), int(bill_id), _money(others), _money(service_tax),
              _money(wct_amt), _money(st_receiver), str(remark or "")[:255], user, str(bill_no or "")[:50],
              actual_date or None)
    out = highrise_direct._run_out("HighriseContracting", _APPROVE_RA_BILL, params, "IsError")
    if not out:
        raise HighRiseError("HighRise did not answer for the RA bill approval.")
    if int(out.get("IsError") or 0):
        raise HighRiseError("HighRise refused: " + (str(out.get("ErrorMessage") or "").strip() or "unknown error"))
    return str(out.get("VNo") or "").strip(), int(out.get("Voucher_Id") or 0)
