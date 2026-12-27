"""
HighRise edits from WhatsApp (owner, 27-Dec-2026 "do"): the two indent changes
the web Requisition Approve screen (RequisitionApprove.aspx, Purchase menu 70)
makes with HighRise's own procedures. Same pattern as highrise_direct's writes:
one fixed statement, typed %d / %s parameters, autocommit (the procedures own
their work), called only from a YES-confirmed features/highrise_edits action.

delete_indent()  HighrisePurchase.dbo.Sp_Web_RequisitionApproveNew1 with
                 @ReqStatus_Id = 5 (Delete) -- exactly what the screen's Delete
                 button runs: it stores Cancel_Remark / Cancel_By / Cancel_Date,
                 writes Requisition_Trail ('Requisition Header Delete') and calls
                 SP_Requisition_Delete (Qty 0, ReqStatus_Id 5, audit trail 205),
                 which refuses an indent with any approved quantity. The rows go
                 in through the procedure's own table type dbo.Typ_ReqApprove (the
                 web passes a DataTable); errors come back per row (IsError /
                 ErrorMessage) in the procedure's final SELECT, not as an exception.
edit_indent_text() HighrisePurchase.dbo.SP_ReqHeaderSpecRem_Update, the same
                 screen's specification (mode 1) / remark (mode 2) edit, with
                 its audit trail (process 204, form 'Requisition Approval').

HighRise has NO procedure that edits an indent's quantity or required date
(Sp_RequisitionHeader_InsertUpdate only inserts), so neither is offered.
"""

import re

import highrise_direct
from highrise_direct import HighRiseError

DB = "HighrisePurchase"
REQ_DELETE = 5
SPEC, REMARK = 1, 2

# Table-valued parameter: a table type cannot be named across databases, so this runs in HighrisePurchase.
_DELETE_INDENT = ("SET NOCOUNT ON; DECLARE @t dbo.Typ_ReqApprove; "
                  "INSERT INTO @t (ReqH_Id, Approved_Qty, Requisition_id, Token_id) VALUES (%d, 0, 0, 0); "
                  "DECLARE @d datetime = GETDATE(); "
                  "EXEC dbo.Sp_Web_RequisitionApproveNew1 @TypReqApp = @t, @Approval_Date = @d, "
                  "@Approved_by = %s, @ReqStatus_Id = 5, @requisition_type = %d, @Cancel_Remark = %s, "
                  "@User_name = %s, @Host_Name = %s;")

_EDIT_TEXT = ("SET NOCOUNT ON; EXEC dbo.SP_ReqHeaderSpecRem_Update @ReqH_id = %d, @Mode = %d, @SpecRemark = %s, "
              "@User_Name = %s, @Comp_Name = %s; SELECT 1 AS Done;")


def _user(user_name, n=50):
    u = str(user_name or "").strip()[:n]
    if not u:
        raise HighRiseError("No HighRise user to act as.")
    return u


def _text(s, n):
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def delete_indent(reqh_id, user_name, reason, requisition_type=1, host="WhatsApp"):
    """Delete one Unapproved indent as the web Requisition Approve screen does. Raises HighRiseError
    with HighRise's own message when it refuses."""
    reason = _text(reason, 1000)
    if not reason:
        raise HighRiseError("A reason is needed to delete an indent.")
    if int(requisition_type) == 2:
        raise HighRiseError("This kind of requisition is not deleted here.")
    user = _user(user_name)
    out = highrise_direct._run_out(DB, _DELETE_INDENT,
                                   (int(reqh_id), user, int(requisition_type or 1), reason, user, str(host)[:50]),
                                   "IsError")
    if not out:
        raise HighRiseError("HighRise did not confirm the delete.")
    if int(out.get("IsError") or 0):
        raise HighRiseError("HighRise refused: " + (_text(out.get("ErrorMessage"), 300) or "not deleted"))
    return True


def edit_indent_text(reqh_id, mode, text, user_name, host="WhatsApp"):
    """Replace an indent's specification (mode 1) or remark (mode 2), up to 255 characters."""
    if int(mode) not in (SPEC, REMARK):
        raise HighRiseError("Only the specification or the remark can be edited.")
    text = _text(text, 255)
    if not text:
        raise HighRiseError("Give the new text.")
    out = highrise_direct._run_out(DB, _EDIT_TEXT, (int(reqh_id), int(mode), text, _user(user_name, 30),
                                                    str(host)[:30]), "Done")
    if not out:
        raise HighRiseError("HighRise did not confirm the change.")
    return True
