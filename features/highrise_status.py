"""
HighRise ERP document status for EVERYONE (owner, 24-Dec-2026: "Any Task, bill,
workflow status can be queried by anyone ... in all TWC, Workflow, Highrise").

Fixed read-only queries (highrise_direct: READ UNCOMMITTED, rolled back), one
document kind at a time, by number. Only status fields come back: number,
date, project, party name, material, quantities, status, approval and the
next document (GRN / bill). No rates, amounts, contacts, bank or tax data.
Free-form HighRise SQL stays with full access (highrise_query).

  po     HighrisePurchase.PO_Header (+ PO_Detail, GRN)        PO_Status
  wo     HighriseContracting.WO_Header                        Wo_Status
  indent HighrisePurchase.Requisition_Header (+ ReqGRN_link)  ReqHeader_Status
  names  HighriseEngineering.Project (ProjNm), Material_Lib (Material_Name)
  grn    HighrisePurchase.GRN                                 GRN_Status (1 / 2), Bill_Id
"""

import re

import highrise_direct
import tasks

NAME = "highrise_status"
PROMPT = ("- HighRise ERP status (anyone may ask): highrise_status for a PO, work order (WO), indent / "
          "requisition or GRN by its number: status, approval, project, party, quantities ordered / "
          "received, GRN and billing. A number can match several projects' serials: show each, or ask "
          "the project.")

_PROJ = "HighriseEngineering.dbo.Project"
_MAT = "HighriseEngineering.dbo.Material_Lib"
_MAX = 5


def _num(ref):
    m = re.search(r"\d{1,9}", str(ref or ""))
    if not m:
        raise tasks.ScopeError("Give the document number (digits), e.g. PO 18189, WO 4451, indent 947693, GRN 181136.")
    return int(m.group(0))


def _proj_filter(project, col):
    words = re.sub(r"[^A-Za-z0-9 ]", " ", str(project or "")).split()
    words = [w for w in words if len(w) >= 2][:3]
    if not words:
        return ""
    likes = " AND ".join(f"pj.ProjNm LIKE '%{w}%'" for w in words)
    return f" AND {col} IN (SELECT pj.ProjNo FROM {_PROJ} pj WHERE {likes})"


def _q(sql, db):
    return highrise_direct.rows(sql, db, limit=_MAX + 1)


def _clean(rows):
    out = []
    for r in rows[:_MAX]:
        out.append({k: (v.strip() if isinstance(v, str) else v) for k, v in r.items() if v not in (None, "")})
    return out


def po(n, project=""):
    rows = _q(f"""
        SELECT TOP {_MAX + 1} h.PO_No AS po_id, h.PO_SrNo AS po_serial, h.Po_Date AS po_date,
               h.ValidTill_Date AS valid_till, pj.ProjNm AS project, s.SuppNm AS supplier,
               st.PO_Status AS status,
               (SELECT COUNT(*) FROM HighrisePurchase.dbo.PO_Detail d WHERE d.PO_No = h.PO_No) AS items,
               (SELECT SUM(d.Qty) FROM HighrisePurchase.dbo.PO_Detail d WHERE d.PO_No = h.PO_No) AS qty_ordered,
               (SELECT SUM(g.Good_Qty) FROM HighrisePurchase.dbo.GRN g JOIN HighrisePurchase.dbo.PO_Detail d
                       ON d.PODetail_Id = g.PODetail_id WHERE d.PO_No = h.PO_No) AS qty_received,
               (SELECT COUNT(DISTINCT g.GRN_No) FROM HighrisePurchase.dbo.GRN g JOIN HighrisePurchase.dbo.PO_Detail d
                       ON d.PODetail_Id = g.PODetail_id WHERE d.PO_No = h.PO_No) AS grns,
               (SELECT MAX(g.GRN_Date) FROM HighrisePurchase.dbo.GRN g JOIN HighrisePurchase.dbo.PO_Detail d
                       ON d.PODetail_Id = g.PODetail_id WHERE d.PO_No = h.PO_No) AS last_grn
          FROM HighrisePurchase.dbo.PO_Header h
          LEFT JOIN {_PROJ} pj ON pj.ProjNo = h.Project_Id
          LEFT JOIN HighrisePurchase.dbo.Supplier s ON s.SuppNo = h.Supplier_Id
          LEFT JOIN HighrisePurchase.dbo.PO_Status st ON st.POStatus_Id = h.PO_Status
         WHERE (h.PO_No = {n} OR h.PO_SrNo = {n}){_proj_filter(project, 'h.Project_Id')}
         ORDER BY h.Po_Date DESC""", "HighrisePurchase")
    return rows


def wo(n, project=""):
    return _q(f"""
        SELECT TOP {_MAX + 1} h.WO_No AS wo_id, h.WO_SrNo AS wo_serial, h.Wo_Date AS wo_date,
               h.WO_Title AS title, pj.ProjNm AS project, c.ContNm AS contractor, st.Status AS status,
               h.ValidTill_Date AS valid_till, h.Completion_Date AS completion_date, h.Last_Revision AS revision
          FROM HighriseContracting.dbo.WO_Header h
          LEFT JOIN {_PROJ} pj ON pj.ProjNo = h.Project_Id
          LEFT JOIN HighriseContracting.dbo.Contractor c ON c.ContNo = h.Contractor_Id
          LEFT JOIN HighriseContracting.dbo.Wo_Status st ON st.Status_id = h.WO_Status
         WHERE (h.WO_No = {n} OR h.WO_SrNo = {n}){_proj_filter(project, 'h.Project_Id')}
         ORDER BY h.Wo_Date DESC""", "HighriseContracting")


def indent(n, project=""):
    return _q(f"""
        SELECT TOP {_MAX + 1} r.ReqH_id AS indent_id, r.ReqSr_no AS indent_serial,
               r.Requisition_Date AS indent_date, r.Requirement_Date AS required_by, pj.ProjNm AS project,
               m.Material_Name AS material, r.Qty AS qty, r.TotApproved_Qty AS qty_approved,
               r.TotOrdered_Qty AS qty_ordered,
               (SELECT SUM(l.Qty) FROM HighrisePurchase.dbo.ReqGRN_link l WHERE l.Requisition_Id = r.ReqH_id) AS qty_received,
               st.Req_Status AS status, r.Cancel_Date AS cancelled_on, r.Cancel_Remark AS cancel_remark
          FROM HighrisePurchase.dbo.Requisition_Header r
          LEFT JOIN {_PROJ} pj ON pj.ProjNo = r.Project_Id
          OUTER APPLY (SELECT TOP 1 ml.Material_Name FROM {_MAT} ml WHERE ml.Material_No = r.Material_Id) m
          LEFT JOIN HighrisePurchase.dbo.ReqHeader_Status st ON st.ReqStatus_id = r.ReqStatus_Id
         WHERE (r.ReqH_id = {n} OR r.ReqSr_no = {n}){_proj_filter(project, 'r.Project_Id')}
         ORDER BY r.ReqH_id DESC""", "HighrisePurchase")


def grn(n, project=""):
    return _q(f"""
        SELECT TOP {_MAX + 1} g.GRN_No AS grn_no, g.GRN_Date AS grn_date, pj.ProjNm AS project,
               m.Material_Name AS material, g.Good_Qty AS qty_good, g.Rejected_Qty AS qty_rejected,
               d.PO_No AS po_id, g.Invoice_no AS invoice_no, g.Challan_No AS challan_no,
               CASE g.GRN_Status WHEN 1 THEN 'Open' WHEN 2 THEN 'Closed' ELSE CAST(g.GRN_Status AS varchar) END AS status,
               CASE WHEN COALESCE(g.Bill_Id, 0) > 0 THEN 'Billed' ELSE 'Not billed yet' END AS billing,
               g.Approved_By AS approved_by, g.Approved_Date AS approved_on
          FROM HighrisePurchase.dbo.GRN g
          LEFT JOIN HighrisePurchase.dbo.PO_Detail d ON d.PODetail_Id = g.PODetail_id
          LEFT JOIN {_PROJ} pj ON pj.ProjNo = g.ProjNo
          OUTER APPLY (SELECT TOP 1 ml.Material_Name FROM {_MAT} ml WHERE ml.Material_No = g.Mat_No) m
         WHERE g.GRN_No = {n}{_proj_filter(project, 'g.ProjNo')}
         ORDER BY g.GRN_Date DESC""", "HighrisePurchase")


KINDS = {"po": po, "wo": wo, "indent": indent, "grn": grn}


def status(kind, ref, project=""):
    kind = (kind or "").strip().lower()
    kind = {"purchase_order": "po", "work_order": "wo", "requisition": "indent", "req": "indent",
            "mrn": "grn"}.get(kind, kind)
    if kind not in KINDS:
        raise tasks.ScopeError("Say which document: po, wo, indent or grn.")
    if not highrise_direct.configured():
        raise tasks.ScopeError("HighRise is not connected right now.")
    rows = KINDS[kind](_num(ref), project)
    out = {"kind": kind, "found": min(len(rows), _MAX), "documents": _clean(rows)}
    if len(rows) > _MAX:
        out["note"] = f"More than {_MAX} match: name the project."
    elif not rows:
        out["note"] = f"No HighRise {kind.upper()} {ref}."
    elif len(rows) > 1:
        out["note"] = "The number matches several documents (id or a project's serial): each is shown."
    return out


TOOLS = [
    {"name": "highrise_status", "who": "all",
     "description": "Status of one HighRise ERP document by number, for anyone: po (purchase order: status, "
                    "supplier, qty ordered / received, GRNs), wo (work order: status, contractor, title), indent "
                    "(requisition: material, qty approved / ordered / received, status), grn (receipt: material, "
                    "qty, PO, invoice, billed or not). Matches the ERP id or the project's serial number.",
     "input_schema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["po", "wo", "indent", "grn"]},
         "ref": {"type": "string", "description": "The document number"},
         "project": {"type": "string", "description": "Optional project name words, to narrow a serial number"}},
         "required": ["kind", "ref"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "highrise_status":
        return status(args.get("kind"), args.get("ref"), args.get("project") or "")
    raise tasks.ScopeError("Unknown tool.")
