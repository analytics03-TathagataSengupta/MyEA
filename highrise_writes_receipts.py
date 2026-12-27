"""
HighRise goods receipt (GRN) write -- one fixed statement, typed parameters.

Owner, 27-Dec-2026 ("do"): GRNs from WhatsApp. The web GRN screen (Site ->
GRN.aspx, AdminTool menu 93 of module 105) saves each PO line it receives with
HighrisePurchase.dbo.SP_GRN_InsertUpdate. That procedure does all the work
itself, so nothing is computed here:
  * checks supplier state, store, non-zero accepted qty, GRN date not before
    the project start, closed stock, duplicate challan (Purchase_Config.
    GRNchallanNoValidation), GRN date after the PO date, received + this qty
    <= PO qty, indent approved qty = PO qty;
  * takes the rate, HSN, taxes T1..T8 and transport / loading / other charges
    pro rata from the PO (PO_Detail, PO_Tax, POH_Tax, RateMaster_Detail);
  * numbers the GRN (GRN_No global, GRN_SrNo per Purchase_Config.GRNSR --
    project-wise for Alcove), sets the status from Purchase_Config.GRN_Approval
    (0 for every Alcove project: status 1, no GRN approval step, no workflow
    token), adds the stock, links the indent (SP_ReqGRNlink), marks the PO
    Completed when fully received, sends HighRise's alert (event 501) and
    writes the audit trail (process 301).
One GRN per PO line, as on the web. GRN date = the server's clock to the
minute (what the web sends). Retained qty, gate register, e-way bill, local
body and internal challan are left empty, as in every Alcove GRN of the last
90 days. Rate is passed as 0: the procedure replaces it with the PO rate.

Purchase bills and RA bills are NOT written from here: see
features/highrise_receipts.py for why.
"""

import datetime as _dt
import decimal

import highrise_direct
from highrise_direct import HighRiseError

_CREATE_GRN = ("SET NOCOUNT ON; DECLARE @g int = 0, @sr int = 0, "
               "@d datetime = DATEADD(minute, DATEDIFF(minute, 0, GETDATE()), 0); "
               "EXEC HighrisePurchase.dbo.SP_GRN_InsertUpdate @GRN_No = @g OUTPUT, @GRN_Date = @d, "
               "@PO_No = %d, @Mat_No = %d, @SuppOrStoreNo = %d, @GRN_Type = 1, @Receiving_Store = %d, "
               "@Good_Qty = %s, @Retained_Qty = 0, @Rejected_Qty = %s, @GRN_Status = 1, @ProjNo = %d, "
               "@Challan_No = %s, @Rate = 0, @Remark = %s, @Brand_Id = %d, @ChDate = %s, @Vehicle_id = %d, "
               "@GateRegNo = '', @Challan_Qty = %s, @GateRegDate = NULL, @LocalBody = 0, @GateRegDateOut = NULL, "
               "@IC_Id = 0, @User_Name = %s, @Comp_Name = %s, @GRN_SrNo = @sr OUTPUT, @Token_No = 0, "
               "@State_id = %d, @EwayBill_Id = 0; "
               "SELECT @g AS GRN_No, @sr AS GRN_SrNo;")

_Q4 = decimal.Decimal("0.0001")
_MAX = decimal.Decimal("100000000")


def _dec(v, zero_ok=False):
    q = decimal.Decimal(str(v)).quantize(_Q4)
    if q < 0 or q >= _MAX or (q == 0 and not zero_ok):
        raise HighRiseError("Quantity must be more than 0." if not zero_ok else "Quantity out of range.")
    return q


def create_grn(podetail_id, material_id, supplier_id, store_id, project_id, state_id, qty, challan_no,
               challan_date, user_name, rejected_qty=0, challan_qty=None, vehicle_id=0, brand_id=0,
               remark="", host="WhatsApp"):
    """Receive `qty` (PO / commercial unit) of one PO line; returns (GRN_No, GRN_SrNo)."""
    good = _dec(qty)
    rej = _dec(rejected_qty or 0, zero_ok=True)
    ch_qty = _dec(challan_qty if challan_qty not in (None, "") else good + rej)
    user = str(user_name or "").strip()[:30]
    if not user:
        raise HighRiseError("No HighRise user to act as.")
    ch_no = str(challan_no or "").strip()[:30]
    if not ch_no:
        raise HighRiseError("Challan number is required.")
    if int(state_id or 0) == 0:
        raise HighRiseError("The PO has no supplier state; HighRise needs it for a GRN.")
    if not isinstance(challan_date, _dt.date):
        raise HighRiseError("Challan date is required.")
    ch_date = _dt.datetime.combine(challan_date if not isinstance(challan_date, _dt.datetime)
                                   else challan_date.date(), _dt.time(0))
    params = (int(podetail_id), int(material_id), int(supplier_id), int(store_id), good, rej, int(project_id),
              ch_no, str(remark or "")[:255], int(brand_id or 0), ch_date, int(vehicle_id or 0), ch_qty,
              user, str(host or "")[:30], int(state_id))
    out = highrise_direct._run_out("HighrisePurchase", _CREATE_GRN, params, "GRN_No")
    if not out or not int(out.get("GRN_No") or 0):
        raise HighRiseError("HighRise did not create the GRN (no number returned).")
    return int(out["GRN_No"]), int(out.get("GRN_SrNo") or 0)
