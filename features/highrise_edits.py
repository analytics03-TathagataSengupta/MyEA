"""
Change or delete HighRise indents from WhatsApp (owner, 27-Dec-2026 "do": edit /
delete / cancel existing documents).

What the web does, and what the bot copies (highrise_writes_edits):
  * Delete an indent: the Requisition Approve screen (RequisitionApprove.aspx,
    Purchase menu 70) has a Delete action with a reason; it runs
    HighrisePurchase.dbo.Sp_Web_RequisitionApproveNew1 with status 5, which
    stores the reason (Cancel_Remark / By / Date), writes Requisition_Trail and
    calls SP_Requisition_Delete (Qty 0, status 5 Deleted, audit trail). The
    audit trail shows approvers deleting indents raised by others, so the right
    needed is the Requisition Approve page right, as on the web.
  * Edit an indent's specification or remark: the same screen, through
    SP_ReqHeaderSpecRem_Update (audit trail 204).
  * Quantity / required date: HighRise has no procedure that edits them (an
    indent is deleted and raised again), so the bot says so.

Before the YES summary, and again on YES, the bot checks:
  * the asker is linked to a HighRise user (an EA: the Director's), who holds
    the Requisition Approve page right (Administrator: every page) and rights to
    the indent's project (open Alcove project);
  * delete: the indent is still Unapproved (status 1), nothing approved and NO
    approved line at all (Requisition) -- stricter than SP_Requisition_Delete,
    which only refuses approved quantity > 0, because the web procedure stores the
    reason before that check and would leave it on an indent it then refuses;
    not an Extra Requisition (type 2);
  * edit: the indent is still waiting for approval (status 1 / 2).

Not done from WhatsApp (see the owner's report): PO / WO amendment, cancel or
foreclose, GRN delete -- money, tax, stock and budget postings; attaching files
-- HighRise keeps them on the ERP server's file share, which the bot cannot reach.
"""

import re

import features
import highrise_direct
import highrise_writes_edits as hwe
import tasks
from features import highrise_indent as hi
from features import highrise_workflow as hw

NAME = "highrise_edits"
MAX_LIST = 30
MAX_DELETE = 10

PROMPT = ("- HighRise indent changes (needs the Requisition Approve right in HighRise, as on the web): "
          "highrise_indents_to_change (project, material, created_by) lists indents still waiting for approval "
          "with indent_id and whether each can be deleted; highrise_prepare_indent_delete with indent ids and a "
          "reason (required); highrise_prepare_indent_edit with one indent_id and a new specification and/or remark. "
          "YES first. HighRise cannot edit an indent's quantity or required date: delete it and raise a new one "
          "(highrise_prepare_indent). PO / WO amendment or cancel, GRN delete and attaching files are done in "
          "HighRise itself.")


def _clean(text, n):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:n]


def _editor(scope):
    me = hi._actor(scope)
    if not hi.has_page(me["user"]):
        raise tasks.ScopeError(f"HighRise user {me['user']} does not have the Requisition Approve right in HighRise, "
                               "where indents are deleted or edited.")
    return me


def _indents(project_ids, reqh_ids=None, material="", created_by="", days=120, limit=MAX_LIST):
    """Indents still waiting for approval (status 1 / 2) in these projects, with whether any line is approved."""
    where = [f"RH.Project_Id IN ({','.join(str(int(p)) for p in project_ids) or '0'})",
             "RH.ReqStatus_Id IN (1, 2)", "ISNULL(RH.Requisition_Type, 1) <> 2"]
    if reqh_ids:
        where.append(f"RH.ReqH_id IN ({','.join(str(int(x)) for x in reqh_ids)})")
    else:
        where.append(f"RH.Entry_Date >= DATEADD(day, -{int(days)}, GETDATE())")
        for w in hi._safe_words(material, 3):
            where.append(f"ML.Material_Name LIKE '%{w}%'")
        cb = re.sub(r"[^A-Za-z0-9._]", "", str(created_by or ""))[:30]
        if cb:
            where.append(f"RH.user_name LIKE '%{cb}%'")
    return hi._q(f"""SELECT TOP {int(limit) + 1} RH.ReqH_id, RH.ReqSr_no, RH.Project_Id, LTRIM(RTRIM(P.ProjNm)) Project,
                            LTRIM(RTRIM(ML.Material_Name)) Material, LTRIM(RTRIM(UL.Unit_Name)) Unit, RH.Qty,
                            ISNULL(RH.TotApproved_Qty, 0) Approved, RH.ReqStatus_Id,
                            ISNULL(RH.Requisition_Type, 1) Requisition_Type, RH.Requirement_Date,
                            LTRIM(RTRIM(RH.user_name)) CreatedBy, LTRIM(RTRIM(RH.Specifications)) Spec,
                            LTRIM(RTRIM(RH.Remark)) Remark, LTRIM(RTRIM(T.TaskNm)) Task,
                            (SELECT COUNT(*) FROM HighrisePurchase.dbo.Requisition R WHERE R.ReqH_id = RH.ReqH_id) Lines,
                            DATEDIFF(day, RH.Entry_Date, GETDATE()) Days
                       FROM HighrisePurchase.dbo.Requisition_Header RH
                       JOIN HighriseEngineering.dbo.Project P ON P.ProjNo = RH.Project_Id
                       JOIN HighriseEngineering.dbo.Material_Lib ML ON ML.Material_No = RH.Material_Id
                       LEFT JOIN HighriseEngineering.dbo.Unit_LIB UL ON UL.Unit_No = ML.Unit_Technical
                       LEFT JOIN HighriseEngineering.dbo.Task T ON T.TaskNo = RH.TaskNo
                      WHERE {' AND '.join(where)}
                      ORDER BY RH.Entry_Date DESC""", limit=limit + 1)


def _why_not_delete(r):
    if int(r.get("ReqStatus_Id") or 0) != 1 or float(r.get("Approved") or 0) > 0:
        return "part approved: HighRise does not delete it"
    if int(r.get("Lines") or 0) > 0:
        return "an approval is already in the Req_App workflow: HighRise does not delete it"
    return ""


def _show(r):
    d = {"indent_id": r["ReqH_id"], "indent_no": r["ReqSr_no"], "project": r["Project"], "material": r["Material"],
         "unit": r.get("Unit") or None, "task": r.get("Task") or None, "qty": round(float(r["Qty"] or 0), 3),
         "approved": round(float(r["Approved"] or 0), 3) or None,
         "required_by": str(r.get("Requirement_Date") or "")[:10] or None, "created_by": r.get("CreatedBy"),
         "days_old": r.get("Days"), "spec": r.get("Spec") or None, "remark": (r.get("Remark") or "")[:150] or None}
    why = _why_not_delete(r)
    d["can_delete"] = not why
    if why:
        d["delete_blocked"] = why
    return {k: v for k, v in d.items() if v not in (None, "")}


def _rows(user, ids):
    pids = [p["ProjNo"] for p in hi._user_projects(user)]
    return {int(r["ReqH_id"]): r for r in _indents(pids, reqh_ids=ids, limit=max(len(ids), 1))}


def _check_delete(user, ids):
    rows = _rows(user, ids)
    out = []
    for rid in ids:
        r = rows.get(rid)
        if not r:
            raise tasks.ScopeError(f"Indent id {rid} is not waiting for approval in a project {user} has rights to "
                                   "(already approved, deleted, or not found).")
        why = _why_not_delete(r)
        if why:
            raise tasks.ScopeError(f"Indent {r['ReqSr_no']} ({r['Material']}): {why}.")
        out.append(r)
    return out


def _check_edit(user, rid):
    r = _rows(user, [rid]).get(rid)
    if not r:
        raise tasks.ScopeError(f"Indent id {rid} is not waiting for approval in a project {user} has rights to.")
    return r


def _tag(params, me):
    return f"[WhatsApp: {params.get('by') or ''} {params.get('code') or ''}" + \
           (f" for {me['for']}" if me["for"] else "") + "]"


# ── tools ───────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "highrise_indents_to_change",
     "description": "HighRise indents still waiting for approval in the asker's HighRise projects (needs the "
                    "Requisition Approve right), to delete or edit: indent id and no, project, material, qty, "
                    "approved, required by, created by, spec, remark, can_delete.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string"}, "material": {"type": "string"},
         "created_by": {"type": "string", "description": "HighRise user name of who raised it."},
         "days": {"type": "integer", "description": "Raised in the last N days (default 120)."}}},
     "who": hw.identities},
    {"name": "highrise_prepare_indent_delete",
     "description": "Prepare deleting up to 10 Unapproved HighRise indents (indent_id from "
                    "highrise_indents_to_change), with the reason HighRise records. YES first.",
     "input_schema": {"type": "object", "properties": {
         "indent_ids": {"type": "array", "items": {"type": "integer"}},
         "reason": {"type": "string"}},
         "required": ["indent_ids", "reason"]},
     "who": hw.identities},
    {"name": "highrise_prepare_indent_edit",
     "description": "Prepare replacing a pending HighRise indent's specification and/or remark (up to 255 "
                    "characters each). Quantity and required date cannot be edited in HighRise. YES first.",
     "input_schema": {"type": "object", "properties": {
         "indent_id": {"type": "integer"}, "specification": {"type": "string"}, "remark": {"type": "string"}},
         "required": ["indent_id"]},
     "who": hw.identities},
]


def run(scope, phone, name, args, state):
    hw._require_configured()
    me = _editor(scope)
    who = me["user"] + (f" for {me['for']}" if me["for"] else "")
    m = scope.me or {}
    base = {"uid": me["uid"], "by": m.get("name") or "", "code": m.get("emp_code") or ""}
    if name == "highrise_indents_to_change":
        projs = hi._user_projects(me["user"], project=args.get("project") or "")
        if not projs:
            raise tasks.ScopeError(f"No open project like “{args.get('project')}” that {me['user']} has rights to.")
        days = max(1, min(int(args.get("days") or 120), 3650))
        rows = _indents([p["ProjNo"] for p in projs], material=args.get("material") or "",
                        created_by=args.get("created_by") or "", days=days)
        return {"highrise_user": me["user"], "count": min(len(rows), MAX_LIST), "more": len(rows) > MAX_LIST,
                "indents": [_show(r) for r in rows[:MAX_LIST]],
                "note": f"Raised in the last {days} days, newest first. Quantity / required date cannot be edited "
                        "in HighRise: delete and raise again."}
    if name == "highrise_prepare_indent_delete":
        ids = []
        for x in args.get("indent_ids") or []:
            try:
                ids.append(int(x))
            except (TypeError, ValueError):
                continue
        if not ids:
            raise tasks.ScopeError("Which indents? List them with highrise_indents_to_change first.")
        if len(ids) > MAX_DELETE or len(set(ids)) != len(ids):
            raise tasks.ScopeError(f"Up to {MAX_DELETE} different indents at a time.")
        reason = _clean(args.get("reason"), 300)
        if len(reason) < 3:
            raise tasks.ScopeError("Why are they being deleted? HighRise records a reason.")
        rows = _check_delete(me["user"], ids)
        lines = [f"• Indent {r['ReqSr_no']} – {r['Project']} – {r['Material']} {float(r['Qty']):g} "
                 f"{r.get('Unit') or ''} (raised by {r['CreatedBy']}, {r['Days']} day(s) ago)" for r in rows]
        summary = (f"HighRise: DELETE {len(rows)} indent(s), as {who}\n" + "\n".join(lines) +
                   f"\nReason: {reason}\nThis cannot be undone (status Deleted).\n"
                   "Reply YES to delete in HighRise (live), NO to cancel.")
        return features.propose(phone, NAME, "delete", {**base, "ids": ids, "reason": reason}, summary, m)
    if name == "highrise_prepare_indent_edit":
        try:
            rid = int(args.get("indent_id"))
        except (TypeError, ValueError):
            raise tasks.ScopeError("Which indent? List with highrise_indents_to_change first.") from None
        if any(args.get(k) not in (None, "") for k in ("qty", "quantity", "required_date")):
            raise tasks.ScopeError("HighRise cannot edit an indent's quantity or required date: delete it and "
                                   "raise a new one.")
        spec, remark = _clean(args.get("specification"), 255), _clean(args.get("remark"), 255)
        if not spec and not remark:
            raise tasks.ScopeError("Give the new specification and/or remark.")
        r = _check_edit(me["user"], rid)
        rows = []
        if spec:
            rows.append(f"• Specification: “{r.get('Spec') or '-'}” → “{spec}”")
        if remark:
            rows.append(f"• Remark: “{(r.get('Remark') or '-')[:150]}” → “{remark}”")
        summary = (f"HighRise: EDIT INDENT {r['ReqSr_no']} – {r['Project']} – {r['Material']}, as {who}\n" +
                   "\n".join(rows) + "\nReply YES to save in HighRise (live), NO to cancel.")
        return features.propose(phone, NAME, "edit", {**base, "id": rid, "spec": spec, "remark": remark}, summary, m)
    raise tasks.ScopeError("Unknown HighRise edit request.")


# ── the confirmed writes ────────────────────────────────────────────────────
def _me(params, actor):
    hw._require_configured()
    scope = tasks.Scope(actor, [actor.get("emp_code")]) if isinstance(actor, dict) else None
    return next((i for i in (hw.identities(scope) if scope else []) if i["uid"] == int(params.get("uid") or 0)), None)


def _delete(params, actor, phone):
    me = _me(params, actor)
    if not me:
        return "HighRise: not deleted: you are no longer linked to that HighRise user."
    if not hi.has_page(me["user"]):
        return f"HighRise: not deleted: {me['user']} no longer has the Requisition Approve right."
    reason = (params.get("reason") or "") + " " + _tag(params, me)
    out = []
    for rid in params.get("ids") or []:
        try:
            r, = _check_delete(me["user"], [int(rid)])
        except tasks.ScopeError as exc:
            out.append(f"✗ {rid}: {exc}")
            continue
        try:
            hwe.delete_indent(int(r["ReqH_id"]), me["user"], reason.strip(),
                              requisition_type=int(r.get("Requisition_Type") or 1))
        except highrise_direct.HighRiseError as exc:
            out.append(f"✗ Indent {r['ReqSr_no']} ({r['Material']}): {exc}")
            continue
        out.append(f"✓ Indent {r['ReqSr_no']} – {r['Material']}: deleted")
    return "HighRise indent delete:\n" + "\n".join(out)


def _edit(params, actor, phone):
    me = _me(params, actor)
    if not me:
        return "HighRise: not saved: you are no longer linked to that HighRise user."
    if not hi.has_page(me["user"]):
        return f"HighRise: not saved: {me['user']} no longer has the Requisition Approve right."
    try:
        r = _check_edit(me["user"], int(params["id"]))
    except tasks.ScopeError as exc:
        return f"HighRise: not saved: {exc}"
    out = []
    for mode, key, label in ((hwe.SPEC, "spec", "Specification"), (hwe.REMARK, "remark", "Remark")):
        text = params.get(key) or ""
        if not text:
            continue
        if mode == hwe.REMARK:          # the audit trail names the HighRise user; the remark says who on WhatsApp
            tag = _tag(params, me)
            text = (text[:255 - len(tag) - 1] + " " + tag) if len(tag) < 200 else text
        try:
            hwe.edit_indent_text(int(r["ReqH_id"]), mode, text, me["user"])
        except highrise_direct.HighRiseError as exc:
            out.append(f"✗ {label}: {exc}")
            continue
        out.append(f"✓ {label} updated")
    return f"HighRise indent {r['ReqSr_no']} ({r['Material']}):\n" + "\n".join(out)


ACTIONS = {"delete": _delete, "edit": _edit}
