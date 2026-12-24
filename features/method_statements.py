"""
Method Statements (New Intrasite V2/APP.py:39860-40285, /method-statements).
Read-only: search, and send the stored PDF.

Data: alcovedb_2024.project_method_statements. The PDF itself is a BLOB in
the row (attachment, attachment_fileName), served by ms_download_attachment
(APP.py:40206); a revision is a new row for the same project / location /
discipline (sub_2) / methodology / identification no.; the dashboard shows
the last 3 entries of each group (ms_build_projects, APP.py:39904).

Access: the dashboard's own allow-list (APP.py:39974); everyone else is
redirected away. Creating / revising (/new, /copy) stays in the portal.
"""

import base64
import re
from datetime import date, datetime

import config
import tasks

NAME = "method_statements"
TABLE = "alcovedb_2024.project_method_statements"
# method_statements() allow-list, APP.py:39974-39986
ALLOWED = {
    'AR000739', 'AR000698', 'AR001575', 'AR001659', 'AR002210',
    'AR001177', 'AR000412', 'AR001837', 'AR001927', 'AR002215',
    'AR000425', 'AR001916', 'AR001481', 'AR000071', 'AR000143',
    'AR002243', 'AR002224', 'AR001700', 'AR001702', 'AR000185',
    'AR000206', 'AR000449', 'AR000817', 'AR001913', 'AR000366',
    'AR000017', 'AR000356', 'AR002221', 'AR000611', 'AR000063',
    'AR000165', 'AR002164', 'AR000623', 'AR000080', 'AR001451',
    'AR001672', 'AR002200', 'AR002169', 'AR001324', 'AR001057',
    'AR001635', 'AR000503', 'AR000220', 'AR000326', 'AR002238',
    'AR000553', 'AR002176', 'AR002218', 'AR001496', 'AR002154',
    'AR000297', 'AR001650', 'AR002209', 'AR002216', 'AR002214',
    'AR002206', 'AR000501', 'AR001275', 'AR001749', 'AR000062',
}
MAX_BYTES = 15 * 1024 * 1024

PROMPT = "- Method Statements: method_statement_search (by words, project, location or MS number; latest revision of each), method_statement_send to send the PDF. Adding or revising one is done in the portal (/method-statements)."


def _allowed(scope):
    return bool(scope.all_access or {scope.me["emp_code"], *scope.me.get("aliases", [])} & ALLOWED)


def _clean(s):
    return re.sub(r"[^A-Za-z0-9 ./&()-]", " ", str(s or "")).strip()[:80]


def _like(s):
    words = _clean(s).split()
    return "%" + "%".join(words) + "%" if words else ""


def _fmt(v):
    if v in (None, ""):
        return ""
    if isinstance(v, (datetime, date)):
        return v.strftime("%d %b %Y")
    try:
        return datetime.fromisoformat(str(v).replace("Z", "")).strftime("%d %b %Y")
    except ValueError:
        return str(v)


_COLS = ("id, project_name, building, sub_2, name_of_methodology, methodology_identification_no, "
         "(attachment IS NOT NULL) AS has_pdf, attachment_fileName, remarks, status, time_stamp, revision_date")


def _view(r):
    out = {"id": r.get("id"), "project": r.get("project_name"), "location": r.get("building"),
           "discipline": r.get("sub_2"), "name": r.get("name_of_methodology"),
           "ms_no": r.get("methodology_identification_no"), "status": r.get("status"),
           "revision_date": _fmt(r.get("revision_date")), "uploaded": _fmt(r.get("time_stamp")),
           "remarks": r.get("remarks"), "pdf": "yes" if str(r.get("has_pdf")) in ("1", "True") else "no"}
    return {k: v for k, v in out.items() if v not in ("", None)}


def _search(args):
    where = []
    q, project, loc = _like(args.get("q")), _like(args.get("project")), _like(args.get("location"))
    if q:
        where.append(f"(name_of_methodology LIKE '{q}' OR methodology_identification_no LIKE '{q}' "
                     f"OR sub_2 LIKE '{q}' OR remarks LIKE '{q}' OR attachment_fileName LIKE '{q}')")
    if project:
        where.append(f"project_name LIKE '{project}'")
    if loc:
        where.append(f"building LIKE '{loc}'")
    st = (args.get("status") or "Active").strip().title()
    if st in ("Active", "Obsolete"):
        where.append(f"status = '{st}'")
    if not where or (len(where) == 1 and st in ("Active", "Obsolete") and not (q or project or loc)):
        rows = tasks._q(f"SELECT project_name, building, COUNT(*) AS n FROM {TABLE} GROUP BY project_name, building "
                        "ORDER BY project_name, building", limit=200)
        return {"projects": rows, "note": "Give words, a project, a location or an MS number to search.",
                "portal": f"{config.INTRASITE_URL}/method-statements"}
    rows = tasks._q(f"SELECT {_COLS} FROM {TABLE} WHERE {' AND '.join(where)} "
                    "ORDER BY project_name, building, sub_2, name_of_methodology, methodology_identification_no, "
                    "time_stamp DESC, id DESC", limit=300)
    if not args.get("all_revisions"):
        seen, keep = set(), []
        for r in rows:                     # newest entry of each group (ms_build_projects' grouping)
            k = (r.get("project_name"), r.get("building"), r.get("sub_2"), r.get("name_of_methodology"),
                 r.get("methodology_identification_no"))
            if k not in seen:
                seen.add(k)
                keep.append(r)
        rows = keep
    out = {"count": len(rows), "method_statements": [_view(r) for r in rows[:40]]}
    if len(rows) > 40:
        out["note"] = f"{len(rows)} match; first 40 shown. Narrow by project or location."
    return out


def _send(args, state):
    try:
        ms_id = int(args.get("id"))
    except (TypeError, ValueError):
        raise tasks.ScopeError("Give the method statement id from the search.")
    meta = tasks._q(f"SELECT id, attachment_fileName, OCTET_LENGTH(attachment) AS size FROM {TABLE} "
                    f"WHERE id = {ms_id}", limit=1)
    if not meta or not meta[0].get("size"):
        raise tasks.ScopeError("Attachment not found.")                  # APP.py:40217
    if int(meta[0]["size"]) > MAX_BYTES:
        raise tasks.ScopeError(f"The PDF is {int(meta[0]['size']) // (1024 * 1024)} MB, too large for WhatsApp: "
                               f"download it from {config.INTRASITE_URL}/attachment/{ms_id}/download")
    if len(state["files"]) >= 5:
        return {"note": "Five files are already attached to this answer; ask again."}
    rows = tasks._q(f"SELECT TO_BASE64(attachment) AS b64 FROM {TABLE} WHERE id = {ms_id}", limit=1)
    data = base64.b64decode(rows[0]["b64"] or "") if rows else b""
    if not data:
        raise tasks.ScopeError("Attachment not found.")
    name = meta[0].get("attachment_fileName") or f"attachment_{ms_id}"
    mime = "application/pdf" if data[:4] == b"%PDF" else "application/octet-stream"   # ms_preview_attachment
    if mime == "application/pdf" and not name.lower().endswith(".pdf"):
        name += ".pdf"
    state["files"].append((data, name, mime))
    return {"attached": name}


def run(scope, phone, name, args, state):
    if not _allowed(scope):
        raise tasks.ScopeError("Method Statements are open only to the portal's Method Statement list.")
    if name == "method_statement_search":
        return _search(args)
    if name == "method_statement_send":
        return _send(args, state)
    raise tasks.ScopeError("Unknown Method Statement tool.")


TOOLS = [
    {"name": "method_statement_search", "who": _allowed,
     "description": "Search Method Statements by words in the name / MS number / discipline, project, location; "
                    "latest revision of each unless all_revisions. status Active (default), Obsolete or any. "
                    "No search words: lists projects and locations.",
     "input_schema": {"type": "object", "properties": {
         "q": {"type": "string"}, "project": {"type": "string"}, "location": {"type": "string"},
         "status": {"type": "string", "enum": ["Active", "Obsolete", "any"]},
         "all_revisions": {"type": "boolean"}}, "additionalProperties": False}},
    {"name": "method_statement_send", "who": _allowed,
     "description": "Send the PDF of one method statement (id from method_statement_search).",
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}},
                      "required": ["id"], "additionalProperties": False}},
]
ACTIONS = {}
JOBS = []
