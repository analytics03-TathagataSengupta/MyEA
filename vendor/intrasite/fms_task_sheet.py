"""One task as a two-column "Field | Value" sheet (PDF or Excel), the layout
the old New Vendor / New Contractor Registration "Task Details" modal printed
(owner request, 06-Nov-2026: the printed copy is filed and ticked by hand).

The FMS Engine's View modal offers the download for the FMS listed in
TASK_SHEETS; the route lives in fms_engine (task_sheet). Everything here is
pure: it takes the task's own row (every value of these two FMS is a column
of `tasks`) and returns bytes.

Rows are (label, column) or (label, (col, col, col)) - a contact row shown as
"(name, mobile, email)" with "-" per blank part, as the old modal did.
"Previous Step Remarks" / "FMS Step Attachment" are the task's latest remark
and file (tasks.remark / tasks.attachment_path), as before. Attachment
columns show the file name only.
"""
import io
import os
from datetime import date, datetime

_CONTACTS = [
    ("Sales",     ("sales_contact_name", "sales_contact_mobile", "sales_contact_email")),
    ("Operation", ("operation_contact_name", "operation_contact_mobile", "operation_contact_email")),
    ("Accounts",  ("accounts_contact_name", "accounts_contact_mobile", "accounts_contact_email")),
]
_TAIL = [
    ("Referred By",           "referred_by"),
    ("Pan Ref",               "pan_ref"),
    ("Pan Number",            "pan_number"),
    ("Pan Attachment",        "pan_attachment_path"),
    ("Tan No",                "tan_no"),
    ("MSME Ref",              "msme_ref"),
    ("MSME Number",           "msme_number"),
    ("GST Ref",               "gst_ref"),
    ("GST No.",               "gst_no"),
    ("Pf Registration No.",   "pf_registration_no"),
    ("ESIC Registration No.", "esic_registration_no"),
    ("Bank Name",             "bank_name"),
    ("Branch Name",           "branch_name"),
    ("Account Name",          "account_name"),
    ("Account Type",          "account_type"),
    ("Account Number",        "account_number"),
    ("IFSC Code",             "ifsc_code"),
    ("Swift Code",            "swift_code"),
]
_HEAD = [
    ("Task ID",                    "task_id"),
    ("Raiser Remarks",             "task_remarks"),
    ("Previous Step Remarks",      "remark"),
    ("FMS Step Attachment",        "attachment_path"),
    ("GST Attachment",             "gst_attachment_path"),
    ("Cheque/Passbook Attachment", "cancelled_cheque_or_passbook_attachment"),
    ("MSME Attachment",            "msme_attachment_path"),
]
_ADDR = [
    ("Billing Name",          "billing_name"),
    ("Deals In",              "deals_in"),
    ("Registered Address",    "registered_address"),
    ("Permanent Address NRI", "permanent_address_nri"),
    ("Billing Address",       "billing_address"),
]

TASK_SHEETS = {
    "new_vendor_registration_fms": {
        "title": "New Vendor Registration",
        "prefix": "Vendor_Details",
        "fields": _HEAD + [
            ("Material Name",         "material_name"),
            ("Material Category",     "material_library"),
            ("P4 Material Name",      "p4_material_name"),
            ("P4 Material Category",  "p4_material_category"),
            ("Vendor Type",           "vendor_type"),
            ("Vendor Name",           "vendor_name"),
            ("Vendor Mobile No.",     "vendor_mobile"),
            ("Vendor Email",          "vendor_email"),
        ] + _ADDR + _CONTACTS + _TAIL,
    },
    "new_contractor_registration_fms": {
        "title": "New Contractor Registration",
        "prefix": "Contractor_Details",
        "fields": _HEAD + [
            ("Labour Name",           "material_name"),
            ("Labour Category",       "contractor_category"),
            ("P4 Labour Name",        "p4_labour_name"),
            ("P4 Labour Category",    "p4_labour_category"),
            ("Contractor Type",       "contractor_type"),
            ("Contractor Name",       "contractor_name"),
            ("Contractor Mobile No.", "contractor_mobile"),
            ("Contractor Email",      "contractor_email"),
        ] + _ADDR + _CONTACTS + _TAIL,
    },
}

_JUNK = ("", "-", "none", "null")


def _cell(raw, col):
    v = (raw or {}).get(col)
    if v is None or str(v).strip().lower() in _JUNK:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%d/%m/%Y %H:%M")
    if isinstance(v, date):
        return v.strftime("%d/%m/%Y")
    v = " ".join(str(v).split())             # stored addresses carry \r\n
    if "attachment" in col:
        v = ", ".join(os.path.basename(p.strip().replace("\\", "/"))
                      for p in v.split(",") if p.strip())
    return v


def sheet_rows(fms_key, raw):
    """[(label, text)] for the task row `raw`; blank values are "—"."""
    out = []
    for label, col in TASK_SHEETS[fms_key]["fields"]:
        if isinstance(col, tuple):
            out.append((label, "(" + ", ".join(_cell(raw, c) or "-" for c in col) + ")"))
        else:
            out.append((label, _cell(raw, col) or "—"))
    return out


def file_name(fms_key, raw, ext):
    tid = (raw or {}).get("task_id")
    return f"{TASK_SHEETS[fms_key]['prefix']}_{tid}.{ext}"


def sheet_pdf(fms_key, raw):
    """A4 PDF: a heading and the bordered two-column table."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape

    rows = sheet_rows(fms_key, raw)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=10 * mm, bottomMargin=10 * mm,
                            title=f"{TASK_SHEETS[fms_key]['title']} - Task {raw.get('task_id')}")
    lab = ParagraphStyle("lab", fontName="Helvetica-Bold", fontSize=9.5, leading=12)
    val = ParagraphStyle("val", fontName="Helvetica", fontSize=9.5, leading=12)
    head = ParagraphStyle("head", fontName="Helvetica-Bold", fontSize=13, leading=16)
    data = [[Paragraph(escape(a), lab), Paragraph(escape(b), val)] for a, b in rows]
    t = Table(data, colWidths=[62 * mm, 118 * mm], repeatRows=0)
    t.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f1f5f9")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    title = f"{TASK_SHEETS[fms_key]['title']} - Task #{raw.get('task_id')}"
    name = _cell(raw, "vendor_name") or _cell(raw, "contractor_name")
    doc.build([Paragraph(escape(title + (f" ({name})" if name else "")), head), Spacer(1, 4 * mm), t])
    return buf.getvalue()


def sheet_xlsx(fms_key, raw):
    """The same two columns as a real .xlsx; every value is text, so a long
    account or mobile number keeps its digits."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = Workbook()
    ws = wb.active
    ws.title = f"Task {raw.get('task_id')}"
    thin = Side(style="thin", color="000000")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    fill = PatternFill("solid", fgColor="F1F5F9")
    for i, (a, b) in enumerate(sheet_rows(fms_key, raw), start=1):
        ca, cb = ws.cell(row=i, column=1, value=a), ws.cell(row=i, column=2, value=b)
        ca.font, ca.fill = Font(bold=True), fill
        cb.number_format = "@"
        for c in (ca, cb):
            c.border = box
            c.alignment = Alignment(vertical="top", wrap_text=True)
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 70
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
