"""
Create HighRise indents (Material Requisitions) from WhatsApp (owner, 27-Dec-2026:
"do it" -- the first of the screens that still needed the website).

What the web Material Requisition screen does, line by line ("Material Wise
Requisition"): pick a project, a WBS task and a material estimated on that
task, a quantity and a required date; HighRise saves each line with
HighrisePurchase.dbo.Sp_RequisitionHeader_InsertUpdate (status 1 Unapproved,
type 1), which numbers it per project and runs HighRise's own checks, audit
trail and alerts. The indent then goes to Requisition Approve as usual.

The bot does the same through highrise_direct.create_indent (a fixed EXEC,
typed parameters), and before showing the YES summary it checks what the web
screen lets a user pick:
  * the asker is linked to a HighRise user (highrise_links.csv; an EA may use
    their Director's), who has rights to the project (AdminTool role rights,
    as SP_Web_GetProjectsByUserId) -- the indent is saved under that user;
  * the project is Alcove's (GUID 504) and not completed (status 5 / 7);
  * the task is in that project, open (not status 5 / 6), and the material is
    estimated on it (Material_Requirement) with a non-zero rate;
  * the quantity fits the estimate balance (estimate less indents not deleted),
    or the summary says plainly that it exceeds it;
  * the required date is today to one year ahead.
Everything is re-checked on YES before each line is saved.

Requisition Approve (owner, 27-Dec-2026 "do": approvals outside the workflow
inbox), as the web RequisitionApprove.aspx: an Unapproved / part-approved indent
is approved for a quantity with HighrisePurchase.dbo.Sp_RequisitionApprove
(highrise_direct.approve_indent), which adds the approved line and opens the
indent's Req_App workflow item (then in highrise_inbox). The bot checks first:
the HighRise user holds the Requisition Approve page right (Purchase menu 70;
Administrator has every page) and rights to the indent's project; the indent is
still Unapproved / Approved-in-part; the quantity is at most what is left on the
indent and, as HighRise checks too, on the task estimate.
"""

import datetime as dt
import decimal
import re

import features
import highrise_direct
import tasks
from features import highrise_workflow as hw

NAME = "highrise_indent"
ENG = "HighriseEngineering"
MAX_LINES = 10
MAX_FIND = 25
PRIORITIES = {"urgent": 1, "high": 2, "normal": 3, "low": 4}
APPROVE_PAGE = (104, 70)          # AdminTool Menu_Master: Purchase - Requisition Approve
MAX_APPROVE_LIST = 30

PROMPT = ("- HighRise indent (material requisition) from WhatsApp, for people linked to a HighRise user: first "
          "highrise_indent_materials (project, material words) to find the task and material ids estimated in "
          "that project with the balance quantity; then highrise_prepare_indent with project_id and lines "
          "(task_no, material_id, qty, required_date YYYY-MM-DD, specification). Never guess ids: list first; "
          "if several tasks match, ask which. Show the summary and ask for YES; nothing is saved until they say yes.\n"
          "- HighRise Requisition Approve (indents not yet approved; needs the Requisition Approve right in HighRise): "
          "highrise_indents_to_approve (project, material, created_by) lists them with indent id, qty left and "
          "estimate left; highrise_prepare_indent_approval with indent ids (and qty only when they approve less "
          "than all that is left). YES first. After this the indent is in the Req_App workflow (highrise_inbox).")


def _safe_words(text, n=4):
    return [w for w in re.sub(r"[^A-Za-z0-9 ]", " ", str(text or "")).split() if len(w) >= 2][:n]


def _q(sql, limit=60, db=ENG):
    return highrise_direct.rows(sql, db, limit=limit)


# ── who acts ────────────────────────────────────────────────────────────────
def _actor(scope):
    """The HighRise user the indent is saved under: the asker's own link, else (an EA) the Director's."""
    ids = hw.identities(scope)
    own = [i for i in ids if not i["for"]]
    pick = (own or ids or [None])[0]
    if not pick:
        raise tasks.ScopeError("You are not linked to a HighRise user yet. Ask the bot owner to link you.")
    return pick


def _user_projects(user, project="", project_id=0):
    """Open Alcove projects the HighRise user has rights to (as the web project list)."""
    u = re.sub(r"[^A-Za-z0-9._ -]", "", str(user))[:30]
    where = [f"LTRIM(RTRIM(U.User_Name)) = '{u}'", "P.GUID = 504", "ISNULL(P.Proj_Status, 0) NOT IN (5, 7)"]
    if project_id:
        where.append(f"P.ProjNo = {int(project_id)}")
    for w in _safe_words(project, 3):
        where.append(f"P.ProjNm LIKE '%{w}%'")
    return _q(f"""SELECT DISTINCT P.ProjNo, LTRIM(RTRIM(P.ProjNm)) ProjNm, P.Startdt
                    FROM H2KAdmin.dbo.Users U
                    JOIN AdminTool.dbo.aspnet_Users AU ON LTRIM(RTRIM(AU.UserName)) = LTRIM(RTRIM(U.User_Name))
                    JOIN AdminTool.dbo.aspnet_UsersInRoles AR ON AR.UserId = AU.UserId
                    JOIN AdminTool.dbo.User_Rights UR ON UR.RoleId = AR.RoleId AND UR.Right_Type = 1 AND UR.[Right] = 1
                    JOIN HighriseEngineering.dbo.Project P ON P.ProjNo = UR.Right_Id
                   WHERE {' AND '.join(where)} ORDER BY 2""", limit=120, db="H2KAdmin")


_INDENTED = """ISNULL((SELECT SUM(CASE WHEN RH.ReqStatus_Id = 3 THEN RH.TotApproved_Qty ELSE RH.Qty END)
                         FROM HighrisePurchase.dbo.Requisition_Header RH
                        WHERE RH.TaskNo = MR.Task_No AND RH.Material_Id = MR.Material_No
                          AND RH.ReqStatus_Id <> 5 AND RH.Requisition_Type <> 2), 0)"""


def _estimates(project_id, material="", pairs=None, limit=MAX_FIND, include_zero=False):
    """Materials estimated on open tasks of the project, with the indent balance. Like the web screen,
    zero-balance lines are left out unless asked for; '(Not to Use)' materials always are."""
    where = [f"T.ProjNo = {int(project_id)}", "ISNULL(T.Status, 0) NOT IN (5, 6)",
             "ML.Material_Name NOT LIKE '%Not to Use%'", "ML.Material_Name NOT LIKE '(NTU)%'"]
    if not pairs and not include_zero:
        where.append(f"ISNULL(MR.Qty_Required, 0) - {_INDENTED} > 0")
    if pairs:
        where.append("(" + " OR ".join(f"(MR.Task_No = {int(t)} AND MR.Material_No = {int(m)})" for t, m in pairs) + ")")
    else:
        words = _safe_words(material)
        if not words:
            raise tasks.ScopeError("Which material? Give a word or two of its name.")
        mid = [w for w in words if w.isdigit()]
        names = " AND ".join(f"ML.Material_Name LIKE '%{w}%'" for w in words if not w.isdigit())
        where.append("(" + " OR ".join(([names] if names else []) + [f"ML.Material_No = {int(w)}" for w in mid]) + ")")
    return _q(f"""SELECT TOP {int(limit) + 1} MR.Task_No, LTRIM(RTRIM(T.TaskNm)) Task, LTRIM(RTRIM(PT.TaskNm)) Under,
                         MR.Material_No, LTRIM(RTRIM(ML.Material_Name)) Material, LTRIM(RTRIM(UL.Unit_Name)) Unit,
                         ISNULL(MR.Qty_Required, 0) Estimated, ISNULL(MR.Price_expected, 0) Rate,
                         {_INDENTED} Indented
                    FROM HighriseEngineering.dbo.Material_Requirement MR
                    JOIN HighriseEngineering.dbo.Task T ON T.TaskNo = MR.Task_No
                    LEFT JOIN HighriseEngineering.dbo.Task PT ON PT.TaskNo = T.Parent
                    JOIN HighriseEngineering.dbo.Material_Lib ML ON ML.Material_No = MR.Material_No
                    LEFT JOIN HighriseEngineering.dbo.Unit_LIB UL ON UL.Unit_No = ML.Unit_Technical
                   WHERE {' AND '.join(where)}
                   ORDER BY ML.Material_Name, T.TaskNm""", limit=limit + 1)


def _num(v):
    return float(v or 0)


def _show(r):
    bal = _num(r["Estimated"]) - _num(r["Indented"])
    d = {"task_no": r["Task_No"], "task": r["Task"], "under": r.get("Under") or None,
         "material_id": r["Material_No"], "material": r["Material"], "unit": r.get("Unit") or None,
         "estimated": round(_num(r["Estimated"]), 3), "already_indented": round(_num(r["Indented"]), 3),
         "balance": round(bal, 3)}
    if not _num(r["Rate"]):
        d["blocked"] = "estimated rate is zero: HighRise refuses an indent until the estimate has a rate"
    return {k: v for k, v in d.items() if v is not None}


def _date(s):
    s = str(s or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            d = dt.datetime.strptime(s, fmt).date()
            break
        except ValueError:
            continue
    else:
        raise tasks.ScopeError(f"Required date “{s}”: give it as YYYY-MM-DD.")
    today = dt.date.today()
    if d < today or d > today + dt.timedelta(days=366):
        raise tasks.ScopeError(f"Required date {d:%d-%b-%Y} must be from today to a year ahead.")
    return d


def _qty(v):
    try:
        q = decimal.Decimal(str(v).replace(",", "").strip())
    except (decimal.InvalidOperation, ValueError):
        raise tasks.ScopeError(f"Quantity “{v}” is not a number.") from None
    if q <= 0 or q >= 100000000:
        raise tasks.ScopeError("Quantity must be more than 0.")
    return q.quantize(decimal.Decimal("0.0001"))


def _clean(text, n):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:n]


def _check(user, project_id, lines):
    """Validate everything; returns (project row, [(line, estimate row, warning)])."""
    projs = _user_projects(user, project_id=project_id)
    if not projs:
        raise tasks.ScopeError(f"HighRise user {user} has no rights to project {project_id}, or it is completed / "
                               "not an Alcove project.")
    proj = projs[0]
    start = proj.get("Startdt")
    if start and str(start)[:10] > dt.date.today().isoformat():
        raise tasks.ScopeError(f"{proj['ProjNm']} starts on {str(start)[:10]}: no indent before the project start.")
    pairs = [(l["task_no"], l["material_id"]) for l in lines]
    est = {(int(r["Task_No"]), int(r["Material_No"])): r for r in _estimates(project_id, pairs=pairs, limit=MAX_LINES * 2)}
    out, used = [], {}
    for l in lines:
        key = (l["task_no"], l["material_id"])
        r = est.get(key)
        if not r:
            raise tasks.ScopeError(f"Material {l['material_id']} is not estimated (or is marked Not to Use) on open task {l['task_no']} of "
                                   f"{proj['ProjNm']}. List with highrise_indent_materials first.")
        if not _num(r["Rate"]):
            raise tasks.ScopeError(f"{r['Material']} on task {r['Task']}: the estimated rate is zero, so HighRise "
                                   "will not take the indent. Get the estimate rate updated first.")
        used[key] = used.get(key, 0) + float(l["qty"])
        bal = _num(r["Estimated"]) - _num(r["Indented"])
        warn = (f"exceeds the estimate balance ({bal:g} {r.get('Unit') or ''}); approval cannot go beyond the "
                f"estimate") if used[key] > bal + 1e-9 else ""
        out.append((l, r, warn))
    return proj, out


def _lines(args):
    raw = args.get("lines") or []
    if not isinstance(raw, list) or not raw:
        raise tasks.ScopeError("Which materials? Give at least one line (task_no, material_id, qty, required_date).")
    if len(raw) > MAX_LINES:
        raise tasks.ScopeError(f"At most {MAX_LINES} lines in one go.")
    out = []
    for x in raw:
        try:
            t, m = int(x.get("task_no")), int(x.get("material_id"))
        except (TypeError, ValueError, AttributeError):
            raise tasks.ScopeError("Each line needs task_no and material_id from highrise_indent_materials.") from None
        out.append({"task_no": t, "material_id": m, "qty": str(_qty(x.get("qty"))),
                    "required_date": _date(x.get("required_date")).isoformat(),
                    "specification": _clean(x.get("specification"), 500)})
    return out


def has_page(user, page=APPROVE_PAGE):
    """The HighRise user holds this web page right through one of their roles (Administrator: all pages)."""
    u = re.sub(r"[^A-Za-z0-9._ -]", "", str(user))[:30]
    if u.lower() == "administrator":
        return True
    module, menu = page
    return bool(_q(f"""SELECT TOP 1 1 ok FROM AdminTool.dbo.aspnet_Users AU
                         JOIN AdminTool.dbo.aspnet_UsersInRoles AR ON AR.UserId = AU.UserId
                         JOIN AdminTool.dbo.User_Rights UR ON UR.RoleId = AR.RoleId AND UR.Right_Type = {int(module)}
                              AND UR.Right_Id = {int(menu)} AND UR.[Right] = 1
                        WHERE LTRIM(RTRIM(AU.UserName)) = '{u}'""", limit=1, db="AdminTool"))


def _pending(project_ids, reqh_ids=None, material="", created_by="", days=120, limit=MAX_APPROVE_LIST):
    """Indents waiting for Requisition Approve in these projects."""
    where = [f"RH.Project_Id IN ({','.join(str(int(p)) for p in project_ids) or '0'})",
             "RH.ReqStatus_Id IN (1, 2)", "ISNULL(RH.Requisition_Type, 1) <> 2", "RH.Qty > ISNULL(RH.TotApproved_Qty, 0)"]
    if reqh_ids:
        where.append(f"RH.ReqH_id IN ({','.join(str(int(x)) for x in reqh_ids)})")
    else:
        where.append(f"RH.Entry_Date >= DATEADD(day, -{int(days)}, GETDATE())")
        for w in _safe_words(material, 3):
            where.append(f"ML.Material_Name LIKE '%{w}%'")
        cb = re.sub(r"[^A-Za-z0-9._]", "", str(created_by or ""))[:30]
        if cb:
            where.append(f"RH.user_name LIKE '%{cb}%'")
    return _q(f"""SELECT TOP {int(limit) + 1} RH.ReqH_id, RH.ReqSr_no, RH.Project_Id, LTRIM(RTRIM(P.ProjNm)) Project,
                         RH.TaskNo, LTRIM(RTRIM(T.TaskNm)) Task, RH.Material_Id, LTRIM(RTRIM(ML.Material_Name)) Material,
                         LTRIM(RTRIM(UL.Unit_Name)) Unit, RH.Qty, ISNULL(RH.TotApproved_Qty, 0) Approved,
                         RH.ReqStatus_Id, ISNULL(RH.Requisition_Type, 1) Requisition_Type, RH.Requisition_Date,
                         RH.Requirement_Date, LTRIM(RTRIM(RH.user_name)) CreatedBy, LTRIM(RTRIM(PR.Priority)) Priority,
                         LTRIM(RTRIM(RH.Specifications)) Spec, LTRIM(RTRIM(RH.Remark)) Remark,
                         ISNULL(MR.Qty_Required, 0) Estimated,
                         ISNULL((SELECT SUM(ISNULL(R.Approved_Qty, 0)) FROM HighrisePurchase.dbo.Requisition R
                                  WHERE R.Material_Id = RH.Material_Id AND R.TaskNo = RH.TaskNo), 0) EstApproved,
                         DATEDIFF(day, RH.Entry_Date, GETDATE()) Days
                    FROM HighrisePurchase.dbo.Requisition_Header RH
                    JOIN HighriseEngineering.dbo.Project P ON P.ProjNo = RH.Project_Id
                    JOIN HighriseEngineering.dbo.Material_Lib ML ON ML.Material_No = RH.Material_Id
                    LEFT JOIN HighriseEngineering.dbo.Unit_LIB UL ON UL.Unit_No = ML.Unit_Technical
                    LEFT JOIN HighriseEngineering.dbo.Task T ON T.TaskNo = RH.TaskNo
                    LEFT JOIN HighriseEngineering.dbo.Material_Requirement MR
                           ON MR.Task_No = RH.TaskNo AND MR.Material_No = RH.Material_Id
                    LEFT JOIN HighrisePurchase.dbo.Priority PR ON PR.Priority_Id = RH.Priority_Id
                   WHERE {' AND '.join(where)}
                   ORDER BY RH.Priority_Id, RH.Entry_Date""", limit=limit + 1)


def _left(r):
    """(qty left on the indent, qty left on the task estimate or None when the indent has no task)."""
    left = _num(r["Qty"]) - _num(r["Approved"])
    est = _num(r["Estimated"]) - _num(r["EstApproved"]) if int(r.get("TaskNo") or 0) > 0 else None
    return left, est


def _show_pending(r):
    left, est = _left(r)
    d = {"indent_id": r["ReqH_id"], "indent_no": r["ReqSr_no"], "project": r["Project"], "material": r["Material"],
         "unit": r.get("Unit") or None, "task": r.get("Task") or None, "qty": round(_num(r["Qty"]), 3),
         "approved": round(_num(r["Approved"]), 3) or None, "left_to_approve": round(left, 3),
         "estimate_left": None if est is None else round(est, 3),
         "required_by": str(r.get("Requirement_Date") or "")[:10] or None, "created_by": r.get("CreatedBy"),
         "days_waiting": r.get("Days"), "priority": r.get("Priority") or None, "spec": r.get("Spec") or None,
         "remark": (r.get("Remark") or "")[:150] or None}
    return {k: v for k, v in d.items() if v not in (None, "")}


def _approver(scope):
    me = _actor(scope)
    if not has_page(me["user"]):
        raise tasks.ScopeError(f"HighRise user {me['user']} does not have the Requisition Approve right in HighRise.")
    return me


def _check_approval(user, items):
    """items: [(reqh_id, qty or None)] -> [(row, Decimal qty)]; raises ScopeError."""
    pids = [p["ProjNo"] for p in _user_projects(user)]
    rows = {int(r["ReqH_id"]): r for r in _pending(pids, reqh_ids=[i for i, _ in items], limit=MAX_LINES)}
    out = []
    for rid, q in items:
        r = rows.get(rid)
        if not r:
            raise tasks.ScopeError(f"Indent id {rid} is not waiting for approval in a project {user} has rights to "
                                   "(already approved, deleted, or not found).")
        left, est = _left(r)
        qty = _qty(q if q not in (None, "") else round(left, 4))
        if float(qty) > left + 1e-9:
            raise tasks.ScopeError(f"Indent {r['ReqSr_no']} ({r['Material']}): only {left:g} left to approve.")
        if est is not None and float(qty) > est + 1e-9:
            raise tasks.ScopeError(f"Indent {r['ReqSr_no']} ({r['Material']}): the task estimate has only {est:g} "
                                   "left; HighRise will not approve more.")
        out.append((r, qty))
    return out


# ── tools ───────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "highrise_indent_materials",
     "description": "For a HighRise indent: the asker's HighRise projects, or, with a project and material words, "
                    "the materials estimated on that project's open WBS tasks with task_no, material_id, unit, "
                    "estimated, already indented and balance quantity.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "Part of the project name, or its id."},
         "material": {"type": "string", "description": "Words of the material name, or its id."},
         "include_zero_balance": {"type": "boolean", "description": "Also lines fully indented already."}}},
     "who": hw.identities},
    {"name": "highrise_prepare_indent",
     "description": "Prepare a HighRise indent (material requisition): project_id and up to 10 lines from "
                    "highrise_indent_materials. Shows the summary; saved in HighRise only after the asker's YES.",
     "input_schema": {"type": "object", "properties": {
         "project_id": {"type": "integer"},
         "lines": {"type": "array", "items": {"type": "object", "properties": {
             "task_no": {"type": "integer"}, "material_id": {"type": "integer"},
             "qty": {"type": "number"}, "required_date": {"type": "string", "description": "YYYY-MM-DD"},
             "specification": {"type": "string"}},
             "required": ["task_no", "material_id", "qty", "required_date"]}},
         "remark": {"type": "string"},
         "priority": {"type": "string", "enum": ["urgent", "high", "normal", "low"]}},
         "required": ["project_id", "lines"]},
     "who": hw.identities},
    {"name": "highrise_indents_to_approve",
     "description": "HighRise indents waiting for Requisition Approve in the projects the asker's HighRise user "
                    "has rights to (needs the Requisition Approve right): indent id and no, project, material, "
                    "task, qty, left to approve, estimate left, required by, created by, days waiting.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string"}, "material": {"type": "string"},
         "created_by": {"type": "string", "description": "HighRise user name of who raised it."},
         "days": {"type": "integer", "description": "Raised in the last N days (default 120)."}}},
     "who": hw.identities},
    {"name": "highrise_prepare_indent_approval",
     "description": "Prepare Requisition Approve of up to 10 HighRise indents (indent_id from "
                    "highrise_indents_to_approve); qty only for approving less than what is left. YES first.",
     "input_schema": {"type": "object", "properties": {
         "items": {"type": "array", "items": {"type": "object", "properties": {
             "indent_id": {"type": "integer"}, "qty": {"type": "number"}}, "required": ["indent_id"]}},
         "remark": {"type": "string"}},
         "required": ["items"]},
     "who": hw.identities},
]


def run(scope, phone, name, args, state):
    hw._require_configured()
    me = _actor(scope)
    if name == "highrise_indent_materials":
        proj = str(args.get("project") or "").strip()
        pid = int(proj) if proj.isdigit() else 0
        projs = _user_projects(me["user"], project="" if pid else proj, project_id=pid)
        if not projs:
            raise tasks.ScopeError(f"No open Alcove project{' like “%s”' % proj if proj else ''} that HighRise user "
                                   f"{me['user']} has rights to.")
        if not args.get("material") or len(projs) > 1:
            return {"highrise_user": me["user"], "projects": [{"project_id": p["ProjNo"], "project": p["ProjNm"]}
                                                               for p in projs[:60]],
                    "note": "Pick one project and give material words." if len(projs) > 1 else "Give material words."}
        p = projs[0]
        rows = _estimates(p["ProjNo"], args.get("material"), include_zero=bool(args.get("include_zero_balance")))
        return {"highrise_user": me["user"], "project_id": p["ProjNo"], "project": p["ProjNm"],
                "count": min(len(rows), MAX_FIND), "more": len(rows) > MAX_FIND,
                "materials": [_show(r) for r in rows[:MAX_FIND]],
                "note": "Not estimated here = cannot be indented from WhatsApp (Material Wise Requisition)."}
    if name == "highrise_prepare_indent":
        try:
            pid = int(args.get("project_id"))
        except (TypeError, ValueError):
            raise tasks.ScopeError("Which project? List with highrise_indent_materials first.") from None
        lines = _lines(args)
        prio = PRIORITIES.get(str(args.get("priority") or "normal").lower(), 3)
        remark = _clean(args.get("remark"), 500)
        proj, checked = _check(me["user"], pid, lines)
        rows = []
        for l, r, warn in checked:
            rows.append(f"• {r['Material']} – {float(l['qty']):g} {r.get('Unit') or ''} by "
                        f"{dt.date.fromisoformat(l['required_date']):%d-%b-%Y}\n  task: {r['Task']}"
                        + (f" (under {r['Under']})" if r.get("Under") else "")
                        + (f"\n  spec: {l['specification']}" if l["specification"] else "")
                        + (f"\n  ⚠ {warn}" if warn else ""))
        who = me["user"] + (f" for {me['for']}" if me["for"] else "")
        summary = (f"HighRise: CREATE INDENT in {proj['ProjNm']} ({len(lines)} line(s)), as {who}, priority "
                   f"{[k for k, v in PRIORITIES.items() if v == prio][0]}\n" + "\n".join(rows) +
                   (f"\nRemark: {remark}" if remark else "") +
                   "\nIt goes to Requisition Approve as usual.\nReply YES to save it in HighRise (live), NO to cancel.")
        m = scope.me or {}
        params = {"project_id": pid, "lines": lines, "priority": prio, "remark": remark, "uid": me["uid"],
                  "by": m.get("name") or "", "code": m.get("emp_code") or ""}
        return features.propose(phone, NAME, "create", params, summary, m)
    if name == "highrise_indents_to_approve":
        me = _approver(scope)
        projs = _user_projects(me["user"], project=args.get("project") or "")
        if not projs:
            raise tasks.ScopeError(f"No open project like “{args.get('project')}” that {me['user']} has rights to.")
        days = max(1, min(int(args.get("days") or 120), 3650))
        rows = _pending([p["ProjNo"] for p in projs], material=args.get("material") or "",
                        created_by=args.get("created_by") or "", days=days)
        return {"highrise_user": me["user"], "count": min(len(rows), MAX_APPROVE_LIST),
                "more": len(rows) > MAX_APPROVE_LIST, "indents": [_show_pending(r) for r in rows[:MAX_APPROVE_LIST]],
                "note": f"Raised in the last {days} days; urgent first. Use indent_id to approve."}
    if name == "highrise_prepare_indent_approval":
        me = _approver(scope)
        items = []
        for x in args.get("items") or []:
            try:
                items.append((int(x.get("indent_id")), x.get("qty")))
            except (TypeError, ValueError, AttributeError):
                continue
        if not items:
            raise tasks.ScopeError("Which indents? List them with highrise_indents_to_approve first.")
        if len(items) > MAX_LINES or len({i for i, _ in items}) != len(items):
            raise tasks.ScopeError(f"Up to {MAX_LINES} different indents at a time.")
        checked = _check_approval(me["user"], items)
        remark = _clean(args.get("remark"), 500)
        lines = [f"• Indent {r['ReqSr_no']} – {r['Project']} – {r['Material']}: approve {float(q):g} "
                 f"{r.get('Unit') or ''} of {_num(r['Qty']) - _num(r['Approved']):g} left (raised by {r['CreatedBy']}, "
                 f"{r['Days']} day(s) ago)" for r, q in checked]
        who = me["user"] + (f" for {me['for']}" if me["for"] else "")
        summary = (f"HighRise: REQUISITION APPROVE {len(checked)} indent(s), as {who}\n" + "\n".join(lines) +
                   (f"\nRemark: {remark}" if remark else "") +
                   "\nEach then goes to the Req_App workflow.\nReply YES to approve in HighRise (live), NO to cancel.")
        m = scope.me or {}
        params = {"items": [[int(r["ReqH_id"]), str(q)] for r, q in checked], "remark": remark, "uid": me["uid"],
                  "by": m.get("name") or "", "code": m.get("emp_code") or ""}
        return features.propose(phone, NAME, "approve", params, summary, m)
    raise tasks.ScopeError("Unknown HighRise indent request.")


# ── the confirmed write ─────────────────────────────────────────────────────
def _create(params, actor, phone):
    hw._require_configured()
    scope = tasks.Scope(actor, [actor.get("emp_code")]) if isinstance(actor, dict) else None
    me = next((i for i in (hw.identities(scope) if scope else []) if i["uid"] == int(params.get("uid") or 0)), None)
    if not me:
        return "HighRise: not saved: you are no longer linked to that HighRise user."
    lines = [{**l, "task_no": int(l["task_no"]), "material_id": int(l["material_id"])} for l in params.get("lines") or []]
    try:
        proj, checked = _check(me["user"], int(params["project_id"]), lines)
    except tasks.ScopeError as exc:
        return f"HighRise: not saved: {exc}"
    tag = f"[WhatsApp: {params.get('by') or ''} {params.get('code') or ''}" + \
          (f" for {me['for']}" if me["for"] else "") + "]"
    remark = ((params.get("remark") or "") + " " + tag).strip()
    out = []
    for l, r, _warn in checked:
        try:
            _rid, sr = highrise_direct.create_indent(
                proj["ProjNo"], l["task_no"], l["material_id"], decimal.Decimal(l["qty"]),
                dt.date.fromisoformat(l["required_date"]), me["user"], specification=l.get("specification") or "",
                remark=remark, priority=int(params.get("priority") or 3))
        except highrise_direct.HighRiseError as exc:
            out.append(f"✗ {r['Material']}: {exc}")
            continue
        out.append(f"✓ Indent {sr}: {r['Material']} {float(l['qty']):g} {r.get('Unit') or ''} (Unapproved, "
                   "waiting for Requisition Approve)")
    return f"HighRise – {proj['ProjNm']}:\n" + "\n".join(out)


def _approve(params, actor, phone):
    hw._require_configured()
    scope = tasks.Scope(actor, [actor.get("emp_code")]) if isinstance(actor, dict) else None
    me = next((i for i in (hw.identities(scope) if scope else []) if i["uid"] == int(params.get("uid") or 0)), None)
    if not me:
        return "HighRise: not approved: you are no longer linked to that HighRise user."
    if not has_page(me["user"]):
        return f"HighRise: not approved: {me['user']} no longer has the Requisition Approve right."
    tag = f"[WhatsApp: {params.get('by') or ''} {params.get('code') or ''}" + \
          (f" for {me['for']}" if me["for"] else "") + "]"
    remark = ((params.get("remark") or "") + " " + tag).strip()
    out = []
    for rid, q in params.get("items") or []:
        try:
            (r, qty), = _check_approval(me["user"], [(int(rid), q)])
        except tasks.ScopeError as exc:
            out.append(f"✗ {rid}: {exc}")
            continue
        try:
            highrise_direct.approve_indent(int(r["ReqH_id"]), qty, me["user"], remark=remark,
                                           requisition_type=int(r.get("Requisition_Type") or 1))
        except highrise_direct.HighRiseError as exc:
            out.append(f"✗ Indent {r['ReqSr_no']} ({r['Material']}): {exc}")
            continue
        out.append(f"✓ Indent {r['ReqSr_no']} – {r['Material']}: {float(qty):g} {r.get('Unit') or ''} approved; "
                   "now in the Req_App workflow")
    return "HighRise Requisition Approve:\n" + "\n".join(out)


ACTIONS = {"create": _create, "approve": _approve}
