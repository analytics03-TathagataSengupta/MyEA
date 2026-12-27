"""
HighRise Purchase Orders from WhatsApp -- the fixed writes (owner, 27-Dec-2026: "do all tasks").

How the web does it (read from the live procedures, 27-Dec-2026):
  * Raise PO (RaisePurchaseOrder.aspx, Purchase menu 78) saves the whole PO with ONE call,
    HighrisePurchase.dbo.Sp_POGenerate_New1, passing four table-valued parameters:
      Typ_POHeader      one header row (supplier, PO date = today, valid till, project, status 5
                        UnApproved, state, company / party GSTN, Remark_Print = delivery date text,
                        Remark = site / tower, POType 1, no other charges);
      Typ_PO_Detail     per PO line one Row_Type 0 row (material, qty, rate, discount, RMDetail_Id =
                        the rate-master row from an approved Quotation Comparison) and per approved
                        indent (HighrisePurchase.Requisition row) one Row_Type 1 row with the same SrNo
                        and the qty taken from it;
      Typ_POHTax        the four other-charge rows (OC types 1-4, all 0 when there are none);
      Typ_TAndC_Detail  the PO's terms (Remark_Detail type 5, ten lines on every Alcove PO).
    The procedure checks project status, rate / tax scheme presence, qty against the indents,
    material category, numbering (Sp_PO_Header_InsertUpdate: per project, PO date locked to today),
    computes the GST per line itself (SP_CalculateTaxProvRec from the rate's tax scheme), splits a
    partly-ordered indent, consumes WBS budget on budget-locked projects, writes the audit trail,
    the document log and HighRise's PO alert -- in its own transaction.
  * PO Browse "Approve" (SP_Web_POStatusUpdate @Status = 0) then sends the PO into the PO Approval
    workflow (process 81, map 1): it validates the PO, picks the map by amount, creates the token and
    marks the lines -2 (Token). Alcove's purchase executives do this a minute after saving.

Both are run here exactly so: one fixed batch each, values only as typed parameters. The PO lines
and terms travel as ONE xml parameter that the batch shreds into the table variables (HighrisePurchase
is at compatibility level 100: no OPENJSON). Before the EXEC the batch re-reads (read-only) that every
indent is still unordered and every rate row still unused, because Sp_POGenerate_New1 first detaches
the given indents from any PO they are on. Nothing here writes any table directly.
"""

import datetime as _dt
import decimal
import re
from xml.sax.saxutils import escape, quoteattr

import highrise_direct
from highrise_direct import HighRiseError, _refused

HOST = "WhatsApp"

_PO_GENERATE = (
    "SET NOCOUNT ON; DECLARE @x xml = %s; "
    "DECLARE @h Typ_POHeader, @d Typ_PO_Detail, @t Typ_POHTax, @c Typ_TAndC_Detail; "
    "DECLARE @no int = 0, @sr varchar(10) = '', @err varchar(2000) = '', @ie tinyint = 0, @doc varchar(255) = ''; "
    "INSERT @d (SrNo, PODetail_Id, Requisition_Id, Material_No, Qty, Rate, Specifications, Brand_Id, Discount, "
    "RMDetail_Id, Row_Type, T1_Amt, T2_Amt, T3_Amt, T4_Amt, T5_Amt, T6_Amt, T7_Amt, T8_Amt) "
    "SELECT r.value('@s', 'int'), 0, r.value('@q', 'int'), r.value('@m', 'int'), r.value('@n', 'decimal(18,4)'), "
    "r.value('@r', 'decimal(18,4)'), r.value('@p', 'varchar(2000)'), 0, r.value('@k', 'money'), r.value('@rm', 'int'), "
    "r.value('@t', 'int'), 0, 0, 0, 0, 0, 0, 0, 0 FROM @x.nodes('/po/d') T(r); "
    "INSERT @c (Header_ID, Detail_ID, Description, Type, Ref_ID, Status, GUID, Sequence_No, Tree_Id, Part_Id) "
    "SELECT r.value('@h', 'int'), 0, r.value('.', 'varchar(max)'), 5, 0, 0, %d, r.value('@q', 'int'), '', 0 "
    "FROM @x.nodes('/po/c') T(r); "
    "IF EXISTS (SELECT 1 FROM @d D JOIN HighrisePurchase.dbo.Requisition R ON R.Requisition_Id = D.Requisition_Id "
    "WHERE D.Row_Type = 1 AND (R.PODetail_Id <> 0 OR R.ReqStatus_Id <> 1 OR R.Procurement_Mode_Id <> 1 "
    "OR R.Project_Id <> %d OR R.Approved_Qty < D.Qty)) "
    "OR EXISTS (SELECT 1 FROM @d D JOIN HighrisePurchase.dbo.PO_Detail P ON P.RMDetail_Id = D.RMDetail_Id WHERE D.Row_Type = 0) "
    "BEGIN RAISERROR('An indent is already on a PO or changed, or the rate was used; list again.', 16, 1); RETURN; END; "
    "INSERT @t (OC_Type, HSNSAC_Code, Tax_Scheme_Id, Amount) VALUES (1, '0', 0, 0), (2, '0', 0, 0), (3, '0', 0, 0), "
    "(4, '0', 0, 0); "
    "INSERT @h (PO_No, Supplier_Id, PO_Date, ValidTill_Date, Project_Id, PO_Status, Tax_Scheme_Id, Remark_Print, Remark, "
    "T_Id, T_Amt, L_Amt, OC1_Amt, OC2_Amt, OC1_Rem, OC2_Rem, T_Incl, L_Incl, OC1_Incl, OC2_Incl, FormC, TaskNo, POType, "
    "UserName, HostName, T_Amt_Lumpsum, Session_id, GUID, State_Id, WorkFlowUserName, TCS_ACNo, TCS_Amount, PO_SrNo, "
    "POType2, TDS_ACNo, TDS_Amount, IS_ISD, Company_GSTN, Party_GSTN) "
    "VALUES (0, %d, %s, %s, %d, 5, 0, %s, %s, 0, 0, 0, 0, 0, '', '', 0, 0, 0, 0, 0, 0, 1, %s, %s, 0, 0, %d, %d, %s, "
    "0, 0, '', 0, 0, 0, 0, %s, %s); "
    "EXEC HighrisePurchase.dbo.Sp_POGenerate_New1 @PO_No = @no OUTPUT, @PO_SrNo = @sr OUTPUT, @Typ_POHeader = @h, "
    "@Typ_Temp_PO_Detail = @d, @Typ_POHTax = @t, @Typ_TAndC_Detail = @c, @ErrorMessage = @err OUTPUT, "
    "@IsError = @ie OUTPUT, @Document_Name = @doc OUTPUT; "
    "SELECT @no AS PO_No_Out, @sr AS PO_SrNo_Out, @ie AS PO_IsError, @err AS PO_Error;")

_PO_SEND = (
    "SET NOCOUNT ON; DECLARE @e nvarchar(1000) = N'', @s smallint = NULL; "
    "EXEC HighrisePurchase.dbo.SP_Web_POStatusUpdate @PODetail_Ids = %s, @Status = 0, @UserName = %s, "
    "@ErrorMsg = @e OUTPUT, @HostName = %s, @FileName = %s, @StatusId = @s OUTPUT, @Remark = %s; "
    "SELECT ISNULL(@e, N'') AS Send_Error, ISNULL(@s, -99) AS Send_Status;")

_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _txt(s, n):
    return _BAD_XML.sub(" ", str(s or ""))[:n]


def _dec(v, places="0.0001"):
    return decimal.Decimal(str(v)).quantize(decimal.Decimal(places))


def po_xml(lines, terms):
    """lines: [{srno, material_id, rate, discount, rmdetail_id, spec, reqs: [(requisition_id, qty)]}],
    terms: [(header_id, text)] in print order. Returns the xml text the batch shreds."""
    out = ["<po>"]
    for l in lines:
        total = sum((_dec(q) for _, q in l["reqs"]), decimal.Decimal(0))
        common = (f" s=\"{int(l['srno'])}\" m=\"{int(l['material_id'])}\" r=\"{_dec(l['rate'])}\""
                  f" k=\"{_dec(l.get('discount') or 0, '0.01')}\" rm=\"{int(l['rmdetail_id'])}\""
                  f" p={quoteattr(_txt(l.get('spec'), 2000))}")
        out.append(f"<d{common} q=\"0\" n=\"{total}\" t=\"0\"/>")
        for rid, q in l["reqs"]:
            out.append(f"<d{common} q=\"{int(rid)}\" n=\"{_dec(q)}\" t=\"1\"/>")
    for i, (hid, text) in enumerate(terms, 1):
        out.append(f"<c h=\"{int(hid)}\" q=\"{i}\">{escape(_txt(text, 4000))}</c>")
    out.append("</po>")
    return "".join(out)


def _run_all(database, statement, params):
    """Run one fixed statement (autocommit: the procedure owns its transaction); every row returned."""
    c = highrise_direct._connect(database)
    rows = []
    try:
        c.autocommit(True)
        cur = c.cursor(as_dict=True)
        try:
            cur.execute(statement, params)
            while True:
                if cur.description:
                    rows.extend(cur.fetchall())
                if not cur.nextset():
                    break
        except Exception as exc:  # noqa: BLE001 - SQL Server's own message, no login in it
            raise _refused(exc) from None
    finally:
        c.close()
    return rows


def create_po(project_id, supplier_id, state_id, company_gstn, party_gstn, valid_till, delivery_date, remark,
              user_name, lines, terms, guid=504, host=HOST):
    """Save one PO (status UnApproved) through Sp_POGenerate_New1; returns (PO_No, PO_SrNo)."""
    user = str(user_name or "").strip()[:30]
    if not user:
        raise HighRiseError("No HighRise user to act as.")
    if not lines or not all(l.get("reqs") for l in lines):
        raise HighRiseError("A PO needs at least one line with an indent.")
    if int(state_id or 0) <= 0:
        raise HighRiseError("No state for the PO.")
    for l in lines:
        if _dec(l["rate"]) <= 0 or any(_dec(q) <= 0 for _, q in l["reqs"]):
            raise HighRiseError("Rate and quantity must be more than 0.")
    now = _dt.datetime.now().replace(microsecond=0)
    valid = _dt.datetime.combine(valid_till, now.time())
    params = (po_xml(lines, terms), int(guid), int(project_id),
              int(supplier_id), now, valid, int(project_id), delivery_date.strftime("%d/%m/%Y"),
              _txt(remark, 4000), user, str(host)[:50], int(guid), int(state_id), user,
              _txt(company_gstn, 15), _txt(party_gstn, 15))
    rows = _run_all("HighrisePurchase", _PO_GENERATE, params)
    out = next((r for r in rows if "PO_No_Out" in r), None)
    if out and (int(out.get("PO_IsError") or 0) or str(out.get("PO_Error") or "").strip()):
        raise HighRiseError("HighRise refused: " + str(out.get("PO_Error") or "error")[:300])
    if not out or not int(out.get("PO_No_Out") or 0):
        raise HighRiseError("HighRise did not create the PO (no number returned).")
    return int(out["PO_No_Out"]), str(out.get("PO_SrNo_Out") or "").strip()


def send_po_for_approval(po_no, podetail_ids, user_name, remark="", host=HOST):
    """PO Browse 'Approve': into the PO Approval workflow (token). Returns the status id HighRise reports."""
    user = str(user_name or "").strip()[:50]
    ids = ",".join(str(int(i)) for i in podetail_ids)
    if not user or not ids:
        raise HighRiseError("Nothing to send for approval.")
    rows = _run_all("HighrisePurchase", _PO_SEND,
                    (ids, user, str(host)[:50], f"POApprovalWorkFlow{int(po_no)}.pdf", _txt(remark, 1000)))
    errs = [str(r.get("ErrMsg") or r.get("Send_Error") or "").strip() for r in rows]
    errs = [e for e in errs if e]
    if errs:
        raise HighRiseError("HighRise refused: " + errs[0][:300])
    last = next((r for r in reversed(rows) if "Send_Status" in r), {})
    return int(last.get("Send_Status") if last.get("Send_Status") is not None else -99)
