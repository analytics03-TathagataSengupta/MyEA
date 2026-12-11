"""
Drawing register (read-only): "latest revision of the T4 slab drawing?".

Where the register lives. Not in Document Control: that app (Document_Control/,
schema alcove_dms) holds flat-sale records (booking forms, KYC, agreements,
tower approvals), every file behind a per-person grant plus a one-time code
sent to the granting admin on each opening (Document_Control/README.md "Access
to files"), which a WhatsApp bot cannot honour. The drawing / revision /
transmittal register is the Construction ERP's (workspace.alcoverealty.in,
Construction_ERP/deploy/app.conf):

  construction_erp.drawings     (sql/construction_erp_schema.sql:460-478)
      number, title, consultant, revision, status AWAITED / GFC / SUPERSEDED,
      received_on, file_url (an S3 key "erp/drawings/YYYY/MM/xxxx_name.pdf",
      storage.py:34-50), wbs_id / task_id.
      A new revision is a NEW row for the same project + number; when it is
      GFC every older live row of that number becomes SUPERSEDED
      (modules/planning_views.py:407-445, "sites only ever see the latest GFC",
      DM-02). The page hides SUPERSEDED rows unless ?all=1 (planning_views.py:390).
  construction_erp.transmittals (schema :480-487): to_party, sent_on, sent_by;
      only a current GFC revision can be issued (planning_views.py:470).
There is no discipline column: "discipline" is matched against the drawing
number, title, consultant and WBS name (e.g. STR, ARCH, MEP).

Who may see what (mirrors Construction_ERP/rbac.py):
  * the register page shows the projects the person holds ANY ERP role on
    (planning_views.py:365-367 -> common.current_project_id -> rbac.projects);
  * roles = ERP_ADMIN_IDS / ERP_DIRECTOR_IDS (all projects, rbac.py:41-62,
    ALL_PROJECT_ROLES :72) + roles derived from employee_master Department /
    Designation, company-wide (rbac.py:77-104, copied below) + explicit grants
    in construction_erp.user_roles (project_id NULL = all, rbac.py:107-129);
  * plus the bot's full-access list (they already read every schema with the
    data tools).
Files: the ERP serves any key under erp/ (storage.url_or_path, storage.py:53-64);
the bot sends it through attachments.fetch('construction_erp', key) with the
15 MB WhatsApp limit, else gives the register link. Registering drawings,
revisions and transmittals stays in the ERP.
"""

import posixpath
import re
from datetime import date, datetime

import tasks

NAME = "drawings"
ERP_DB = "construction_erp"
ERP_URL = "https://workspace.alcoverealty.in"
PORTAL = "construction_erp"

PROMPT = ("- Drawings (Construction ERP drawing register): drawing_search by words (number / title), project, "
          "discipline; newest revision of each drawing first, SUPERSEDED ones marked (latest_only hides them, as "
          "the register does). drawing_send attaches the drawing file (id from drawing_search, or the drawing "
          "number + revision). Registering drawings, revisions and transmittals is done in the ERP.")

# rbac.py:41-47, 51-62 (fixed lists) and :72 ALL_PROJECT_ROLES
ERP_ADMIN_IDS = {"AR000063", "AR000623", "AR000773", "AR002251", "AR002252"}
ERP_DIRECTOR_IDS = {"AR000979", "AR000984", "AR000582", "AR000046", "AR000146", "AR001534"}

# rbac.py:77-104, unchanged
_DEPT_ROLE = (
    (re.compile(r'^planning$', re.I), 'PLANNER'),
    (re.compile(r'^(qs & billing|budgeting dept\.|budget mis|contracts)$', re.I), 'QS'),
    (re.compile(r'^purchase$', re.I), 'PURCHASE'),
    (re.compile(r'^store$', re.I), 'STORE'),
    (re.compile(r'^quality$', re.I), 'QC'),
    (re.compile(r'^(accounts|finance|banking)$', re.I), 'ACCOUNTS'),
)
_SITE_DEPT = re.compile(
    r'^(civil|mep|facade|fire department|plant & machinery|surveyor|aluform|scaffolding'
    r'|ani-site|delhi-site|dc-ass|architecture|operations dept|health safety)', re.I)
_SITE_STAFF = re.compile(
    r'engineer|supervisor|manager|foreman|executive|officer|surveyor|coordinator'
    r'|data entry|\bdeo\b|controller|head|in-?charge', re.I)
_NOT_SITE = re.compile(r'golf|house|security|canteen|driver', re.I)
_HEAD = re.compile(r'\b(sr\.? manager|senior manager|general manager|gm|agm|dgm|head'
                   r'|vice president|plant manager|project manager)\b', re.I)

# storage.py:17 (what the ERP accepts) and :55 (what it serves)
FILE_TYPES = {'.jpg', '.jpeg', '.png', '.webp', '.heic', '.pdf', '.dwg', '.dxf', '.xlsx', '.xls', '.csv'}


class ErpUnavailable(Exception):
    """The ERP schema cannot be read on this data connection."""


def derived_roles(department, designation):
    dept, desig = (department or '').strip(), (designation or '').strip()
    roles = set()
    for rx, role in _DEPT_ROLE:
        if rx.search(dept):
            roles.add(role)
    if _SITE_DEPT.search(dept) and _SITE_STAFF.search(desig) and not _NOT_SITE.search(desig):
        roles.add('SITE_ENGINEER')
        if _HEAD.search(desig):
            roles.add('PROJECT_HEAD')
    return roles


def erp_q(sql, limit=400):
    try:
        return tasks._q(sql, database=ERP_DB, limit=limit)
    except tasks.ScopeError:
        raise
    except Exception as exc:  # noqa: BLE001 - MCP / MySQL refusal
        msg = str(exc).lower()
        if any(w in msg for w in ("permit", "access", "denied", "not allowed", "unknown database")):
            raise ErpUnavailable(str(exc)[:160]) from exc
        raise


def _mine(scope):
    return {scope.me["emp_code"], *scope.me.get("aliases", [])}


def _lit(s):
    return "'" + str(s).replace("\\", "").replace("'", "") + "'"


def erp_roles(scope):
    """{role: set(project_id | None)} as rbac.load() builds it."""
    codes = sorted(c for c in _mine(scope) if re.fullmatch(r"[A-Z]{2}\d{4,8}", c or ""))
    roles = {}
    if codes:
        for r in erp_q(f"SELECT role, project_id FROM {ERP_DB}.user_roles WHERE is_view = 1 "
                       f"AND emp_code IN ({','.join(_lit(c) for c in codes)})", limit=200):
            pid = r.get("project_id")
            roles.setdefault(str(r.get("role") or "").upper(), set()).add(int(pid) if pid not in (None, "") else None)
    for role in derived_roles(scope.me.get("department"), scope.me.get("designation")):
        roles.setdefault(role, set()).add(None)
    if _mine(scope) & ERP_ADMIN_IDS:
        roles.setdefault("ADMIN", set()).add(None)
    if _mine(scope) & ERP_DIRECTOR_IDS:
        roles.setdefault("DIRECTOR", set()).add(None)
    for r in {"ADMIN", "DIRECTOR"} & set(roles):
        roles[r] = {None}
    return roles


def visible_project_ids(scope):
    """None = every project (rbac.project_ids); else a set (maybe empty)."""
    if scope.all_access:
        return None
    ids = set()
    for s in erp_roles(scope).values():
        if None in s:
            return None
        ids |= s
    return ids


def clean(s, n=80):
    return re.sub(r"[^A-Za-z0-9 ./&()_-]", " ", str(s or "")).strip()[:n]


def like_words(s):
    """'%w1%w2%' for LIKE, or '' when nothing usable."""
    words = [w for w in clean(s).replace("%", " ").replace("_", " ").split() if w]
    return "%" + "%".join(words) + "%" if words else ""


def fmt(v):
    if v in (None, ""):
        return ""
    if isinstance(v, (datetime, date)):
        return v.strftime("%d %b %Y")
    try:
        return datetime.fromisoformat(str(v).replace("Z", "")[:19]).strftime("%d %b %Y")
    except ValueError:
        return str(v)


def resolve_projects(scope, project, visible):
    """Projects matching the text that the asker may see: [(id, code, name)].
    Raises ScopeError for a project that exists but is not theirs."""
    where = ["is_view = 1"]
    pl = like_words(project)
    if project and not pl:
        raise tasks.ScopeError("Give the project name or code.")
    if pl:
        where.append(f"(code LIKE '{pl}' OR name LIKE '{pl}' OR site_name LIKE '{pl}')")
    rows = erp_q(f"SELECT id, code, name FROM {ERP_DB}.projects WHERE {' AND '.join(where)} ORDER BY id DESC",
                 limit=200)
    mine = [r for r in rows if visible is None or int(r["id"]) in visible]
    if pl and rows and not mine:
        raise tasks.ScopeError("That project is not one you have a Construction ERP role on, so the ERP does not "
                               "show it to you.")
    if pl and not rows:
        raise tasks.ScopeError(f"No Construction ERP project matches '{clean(project)}'.")
    return mine


def _unavailable(what, link):
    return {"available": False,
            "note": (f"The {what} is in the Construction ERP (schema construction_erp), which this bot's data "
                     f"connection is not allowed to read yet. Open it in the ERP: {link}")}


# ── drawing_search ──────────────────────────────────────────────────────────
_COLS = ("d.id, d.project_id, p.code AS project_code, p.name AS project_name, d.number, d.title, d.consultant, "
         "d.revision, d.status, d.received_on, d.file_url, d.created_at, w.name AS wbs_name")


def _view(r, latest_ids, last_tx):
    out = {"id": r.get("id"), "project": r.get("project_code") or r.get("project_name"),
           "number": r.get("number"), "title": r.get("title"), "revision": r.get("revision") or None,
           "status": r.get("status"), "received_on": fmt(r.get("received_on")) or None,
           "consultant": r.get("consultant") or None, "wbs": r.get("wbs_name") or None,
           "file": "yes" if r.get("file_url") else "no"}
    if r.get("status") == "SUPERSEDED":
        out["superseded"] = True
        out["note"] = "SUPERSEDED: not for construction"
    elif int(r["id"]) in latest_ids:
        out["latest"] = True
    tx = last_tx.get(int(r["id"]))
    if tx:
        out["last_transmittal"] = f"{tx.get('to_party')} on {fmt(tx.get('sent_on'))}"
    return {k: v for k, v in out.items() if v not in (None, "")}


def drawing_search(scope, args):
    visible = visible_project_ids(scope)
    if visible is not None and not visible:
        raise tasks.ScopeError("You have no Construction ERP role, so the drawing register is not open to you "
                               "(the ERP shows a 'no access yet' page).")
    projects = resolve_projects(scope, args.get("project"), visible)
    if not projects:
        return {"count": 0, "drawings": [], "note": "No Construction ERP project is open to you."}
    pids = [int(p["id"]) for p in projects]
    where = ["d.is_view = 1", f"d.project_id IN ({','.join(map(str, pids))})"]
    for key in ("text", "discipline"):
        q = like_words(args.get(key))
        if args.get(key) and not q:
            raise tasks.ScopeError(f"Give some letters or numbers for {key}.")
        if q:
            where.append(f"(d.number LIKE '{q}' OR d.title LIKE '{q}' OR d.consultant LIKE '{q}' "
                         f"OR w.name LIKE '{q}')")
    if not (args.get("text") or args.get("discipline") or args.get("project")):
        rows = erp_q(f"SELECT p.code AS project, d.status, COUNT(*) AS n FROM {ERP_DB}.drawings d "
                     f"JOIN {ERP_DB}.projects p ON p.id = d.project_id WHERE {' AND '.join(where)} "
                     "GROUP BY p.code, d.status ORDER BY p.code, d.status", limit=200)
        return {"register": rows, "note": "Give words of the drawing number / title, a project or a discipline.",
                "portal": f"{ERP_URL}/planning/drawings"}
    latest_only = args.get("latest_only", True) is not False
    rows = erp_q(f"SELECT {_COLS} FROM {ERP_DB}.drawings d JOIN {ERP_DB}.projects p ON p.id = d.project_id "
                 f"LEFT JOIN {ERP_DB}.wbs_nodes w ON w.id = d.wbs_id WHERE {' AND '.join(where)} "
                 "ORDER BY d.project_id, d.number, d.id DESC", limit=400)
    # newest live row per project + number (revisions are new rows, planning_views.py:427)
    latest_ids, seen = set(), set()
    for r in rows:
        k = (r.get("project_id"), str(r.get("number") or "").strip().upper())
        if k not in seen and r.get("status") != "SUPERSEDED":
            seen.add(k)
            latest_ids.add(int(r["id"]))
    if latest_only:
        rows = [r for r in rows if r.get("status") != "SUPERSEDED"]      # the register's default view
    ids = [int(r["id"]) for r in rows[:40]]
    last_tx = {}
    if ids:
        for t in erp_q(f"SELECT drawing_id, to_party, sent_on FROM {ERP_DB}.transmittals WHERE is_view = 1 "
                       f"AND drawing_id IN ({','.join(map(str, ids))}) ORDER BY id DESC", limit=200):
            last_tx.setdefault(int(t["drawing_id"]), t)
    out = {"count": len(rows), "drawings": [_view(r, latest_ids, last_tx) for r in rows[:40]],
           "shown": "current revisions (superseded hidden)" if latest_only else "every revision, newest first",
           "portal": f"{ERP_URL}/planning/drawings" + (f"?project={pids[0]}" if len(pids) == 1 else "")}
    if not rows:
        out["note"] = "No drawing matches."
    elif len(rows) > 40:
        out["note"] = f"{len(rows)} match; first 40 shown. Narrow by project, number or title."
    return out


# ── drawing_send ────────────────────────────────────────────────────────────
def _pick(scope, args, visible):
    did = args.get("id")
    if did not in (None, ""):
        try:
            did = int(did)
        except (TypeError, ValueError):
            raise tasks.ScopeError("Give the drawing id from drawing_search.")
        rows = erp_q(f"SELECT {_COLS} FROM {ERP_DB}.drawings d JOIN {ERP_DB}.projects p ON p.id = d.project_id "
                     f"LEFT JOIN {ERP_DB}.wbs_nodes w ON w.id = d.wbs_id WHERE d.id = {did} AND d.is_view = 1",
                     limit=1)
        if not rows:
            raise tasks.ScopeError(f"No drawing {did} in the register.")
        return rows[0], False
    number = clean(args.get("number"), 60)
    if not number:
        raise tasks.ScopeError("Give the drawing id (from drawing_search) or its number.")
    where = ["d.is_view = 1", f"d.number = {_lit(number)}"]
    if args.get("project"):
        projects = resolve_projects(scope, args.get("project"), visible)
        where.append(f"d.project_id IN ({','.join(str(int(p['id'])) for p in projects) or '0'})")
    rev = clean(args.get("revision"), 10)
    if rev:
        where.append(f"d.revision = {_lit(rev)}")
    rows = erp_q(f"SELECT {_COLS} FROM {ERP_DB}.drawings d JOIN {ERP_DB}.projects p ON p.id = d.project_id "
                 f"LEFT JOIN {ERP_DB}.wbs_nodes w ON w.id = d.wbs_id WHERE {' AND '.join(where)} "
                 "ORDER BY (d.status = 'SUPERSEDED'), (d.status = 'GFC') DESC, d.id DESC", limit=20)
    if not rows:
        raise tasks.ScopeError(f"No drawing {number}" + (f" revision {rev}" if rev else "") + " in the register.")
    if len({r.get("project_id") for r in rows}) > 1:
        raise tasks.ScopeError("That number is on more than one project: say which project, or use the id.")
    return rows[0], bool(rev)


def drawing_send(scope, args, state):
    visible = visible_project_ids(scope)
    if visible is not None and not visible:
        raise tasks.ScopeError("You have no Construction ERP role, so the drawing register is not open to you.")
    r, asked_rev = _pick(scope, args, visible)
    if visible is not None and int(r["project_id"]) not in visible:
        raise tasks.ScopeError("That drawing's project is not one you have a Construction ERP role on.")
    link = f"{ERP_URL}/planning/drawings?project={int(r['project_id'])}" + \
        ("&all=1" if r.get("status") == "SUPERSEDED" else "")
    head = {"id": r["id"], "number": r.get("number"), "title": r.get("title"),
            "revision": r.get("revision") or None, "status": r.get("status")}
    head = {k: v for k, v in head.items() if v not in (None, "")}
    if r.get("status") == "SUPERSEDED" and not (asked_rev or args.get("id")):
        raise tasks.ScopeError("Only a superseded revision matches; sites work from the latest GFC (DM-02). "
                               "Ask for that revision explicitly if it is really needed.")
    key = str(r.get("file_url") or "").strip()
    if not key:
        return dict(head, note="No file is uploaded for this revision in the register.", portal=link)
    if key.lower().startswith(("http://", "https://")):
        return dict(head, link=key)
    if ".." in key or not key.startswith("erp/"):                    # storage.url_or_path
        return dict(head, note="The ERP does not serve this file path; open the register.", portal=link)
    if posixpath.splitext(key)[1].lower() not in FILE_TYPES:
        return dict(head, note="This file type is not one the ERP serves; open the register.", portal=link)
    if len(state["files"]) >= 5:
        return dict(head, note="Five files are already attached to this answer; ask again.")
    import attachments
    try:
        data, fname, mime = attachments.fetch(PORTAL, key)
    except attachments.AttachmentError as exc:
        return dict(head, note=f"{exc} Download it from the register instead.", portal=link)
    base = re.sub(r"^[0-9a-f]{8}_", "", fname)                       # storage.save's random prefix
    rev = r.get("revision")
    stem, ext = posixpath.splitext(base)
    if rev and str(rev) not in stem:
        base = f"{stem}_rev{clean(rev, 10).replace(' ', '')}{ext}"
    state["files"].append((data, base, mime))
    out = dict(head, attached=base)
    if r.get("status") == "SUPERSEDED":
        out["warning"] = "SUPERSEDED revision: not for construction."
    elif r.get("status") != "GFC":
        out["warning"] = "Not yet GFC (status AWAITED)."
    return out


def run(scope, phone, name, args, state):
    try:
        if name == "drawing_search":
            return drawing_search(scope, args)
        if name == "drawing_send":
            return drawing_send(scope, args, state)
    except ErpUnavailable:
        return _unavailable("drawing register", f"{ERP_URL}/planning/drawings")
    raise tasks.ScopeError("Unknown drawing tool.")


TOOLS = [
    {"name": "drawing_search", "who": "all",
     "description": "Search the Construction ERP drawing register by words of the drawing number / title, project "
                    "and discipline (matched in number, title, consultant, WBS). Newest revision of each drawing "
                    "first, with status GFC / AWAITED / SUPERSEDED, received date and last transmittal. "
                    "latest_only (default true) hides superseded revisions, like the register; false lists every "
                    "revision with superseded ones marked. Only projects the asker has an ERP role on.",
     "input_schema": {"type": "object", "properties": {
         "text": {"type": "string", "description": "words of the number or title, e.g. 'T4 slab'"},
         "project": {"type": "string"}, "discipline": {"type": "string"},
         "latest_only": {"type": "boolean"}}, "additionalProperties": False}},
    {"name": "drawing_send", "who": "all",
     "description": "Attach a drawing file from the register: the id from drawing_search, or the drawing number "
                    "(+ revision, + project if the number repeats). Without a revision the current GFC is sent. "
                    "Over 15 MB or no file: gives the register link instead.",
     "input_schema": {"type": "object", "properties": {
         "id": {"type": "integer"}, "number": {"type": "string"}, "revision": {"type": "string"},
         "project": {"type": "string"}}, "additionalProperties": False}},
]
ACTIONS = {}
JOBS = []
