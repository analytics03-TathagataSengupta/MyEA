"""
HighRise ERP workflow from WhatsApp (owner, 27-Dec-2026: "allow to do work from
WhatsApp ... do in live all modules"; "All EAs in my db will have access to
their Director HighRise Ids").

Every HighRise approval -- indent (Req_App), PO, WO, supply / service / admin
bills and the rest -- runs through one workflow engine in H2KAdmin: an item is
a token; each step is a Token_Transaction row; the latest row of a token with
Status 0 (pending) or 3 (returned) is waiting for its ToCat_Id category, or for
to_userid when one person was chosen. The web inbox acts on it with
H2KAdmin.dbo.SP_WEB_Token_Process (approve 1 / send back 2 / close 4), which
moves the item to the next level, or at the last level applies the final
effect (SP_ConsumeToken_Insert: the indent / PO / WO / bill is approved), and
writes HighRise's own audit trail. This module calls that procedure and nothing
else (highrise_direct.token_process).

Who may act
  * Only an employee linked to a HighRise user in highrise_links.csv
    (reviewed by the owner: HighRise user id, user name, emp code).
  * A Director's EA (access.PC_DIRECTOR_EAS) also gets the Director's HighRise
    inbox; the remark says the EA acted on the Director's behalf.
  * Only items waiting for one of those HighRise users: to_userid is theirs,
    or the item is waiting for a category they are in with no person chosen.
  * Every action is shown first and runs only after the asker's YES; the
    action re-reads the item and re-checks all of the above before calling.

Routing (Alcove's company GUID 504 makes the procedure skip its own "do not
skip a level" check, so the bot keeps the map order itself)
  approve      next level of the token's map (Token_Map), or the final
               approval at the last level. With forward_to: to that HighRise
               user, in their category on this map (bill flows route freely).
  send_back    one level back (the procedure picks it); only where the map
               allows send back at this level.
  close        ends the workflow (status Closed).
  A level that needs a document (Doc_Mandatory) is refused when the item has
  no document attached: attach it in HighRise.
"""

import csv
import os
import re
import threading
import time

import access
import config
import features
import highrise_direct
import tasks

NAME = "highrise_workflow"
LINKS_FILE = os.environ.get("HIGHRISE_LINKS_FILE") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "highrise_links.csv")
DB = "H2KAdmin"
MAX_LIST = 40
MAX_BATCH = 10
ACTIONS_STATUS = {"approve": highrise_direct.TOKEN_APPROVE, "send_back": highrise_direct.TOKEN_SEND_BACK,
                  "close": highrise_direct.TOKEN_CLOSE}

PROMPT = ("- HighRise workflow (people linked to a HighRise user; a Director's EA also gets the Director's "
          "inbox): 'my HighRise approvals' / 'pending WOs in HighRise' -> highrise_inbox (kind wo / po / indent / "
          "bill / all, project). To act: highrise_prepare_action with the item ids from highrise_inbox, action "
          "approve / send_back / close, a remark (required for send back and close), and forward_to (a HighRise "
          "user name or person) only when they name who it goes to. Show the summary and ask for YES; nothing "
          "changes in HighRise until they say yes. Never guess an item id: list first.")

_LINKS = {"at": 0.0, "mtime": None, "rows": []}
_LOCK = threading.Lock()


# ── links ───────────────────────────────────────────────────────────────────
def links():
    """[{uid, user, code}] from highrise_links.csv (re-read when it changes)."""
    try:
        mtime = os.path.getmtime(LINKS_FILE)
    except OSError:
        return []
    with _LOCK:
        if _LINKS["mtime"] != mtime:
            rows = []
            with open(LINKS_FILE, newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        rows.append({"uid": int(r["highrise_user_id"]), "user": (r["highrise_user"] or "").strip(),
                                     "code": (r["emp_code"] or "").strip().upper()})
                    except (KeyError, TypeError, ValueError):
                        continue
            _LINKS.update(mtime=mtime, rows=[r for r in rows if r["user"] and r["code"]])
        return list(_LINKS["rows"])


def _own_codes(scope):
    me = scope.me or {}
    return {c.upper() for c in [me.get("emp_code"), *(me.get("aliases") or [])] if c}


def identities(scope):
    """HighRise users the asker may act as: [{uid, user, code, for}] where
    `for` is '' for themselves or the Director's name for an EA."""
    own = _own_codes(scope)
    if view_only(scope):
        return []                   # HighRise view only: no user to act as (owner, 01-Jan-2027)
    directors = {}
    for c in own:
        if c in access.PC_DIRECTOR_EAS:
            for d in access.director_codes(c):
                directors[d] = access.PC_DIRECTORS.get(d, d)
    out = []
    for l in links():
        if l["code"] in own:
            out.append({**l, "for": ""})
        elif l["code"] in directors:
            out.append({**l, "for": directors[l["code"]]})
    return out


def view_only(scope):
    """PC tier (access.PC: Process Coordinators, Subrata Das, Sagar Das): every
    HighRise item visible, none actionable (owner, 01-Jan-2027: "Not Editable of Highrise")."""
    own = _own_codes(scope)
    return access.is_pc(own) and not access.is_full_access(own)


def full(scope):
    """Full ERP access (owner, 27-Dec-2026: "FULL_ACCESS_CODES ... have all erp access too"): every
    pending workflow item, any person's; they act under their OWN linked HighRise user, so HighRise's
    audit trail names the real person. The PC tier sees every item too, but view only."""
    return bool(_own_codes(scope) & (set(access.NAMED_FULL) | {c.upper() for c in config.FULL_ACCESS_CODES})) \
        or view_only(scope)


def linked(scope):
    return full(scope) or bool(identities(scope))


# ── reads ───────────────────────────────────────────────────────────────────
_KINDS = {"wo": "ty.TokenType_Name LIKE '%WO%'", "po": "ty.TokenType_Name LIKE '%PO%'",
          "indent": "(ty.TokenType_Name LIKE '%Req%' OR tt.Process_Id = 160)",
          "bill": "ty.TokenType_Name LIKE '%Bill%'"}


def _ids(xs):
    return ",".join(str(int(x)) for x in xs) or "0"


def _inbox(uids, kind="", project="", transaction_ids=None, limit=MAX_LIST, include_old=False):
    u = _ids(uids or [])
    where = ["1 = 1"] if uids is None else [  # None = every item (full access)
        f"(tt.to_userid IN ({u}) OR (ISNULL(tt.to_userid, 0) = 0 AND tt.ToCat_Id IN "
        f"(SELECT uic.Cat_Id FROM H2KAdmin.dbo.Users_In_Cat uic WHERE uic.User_Id IN ({u}))))"]
    if kind in _KINDS:
        where.append(_KINDS[kind])
    words = [w for w in re.sub(r"[^A-Za-z0-9 ]", " ", str(project or "")).split() if len(w) >= 2][:3]
    for w in words:
        where.append(f"p.ProjNm LIKE '%{w}%'")
    if transaction_ids:
        where.append(f"tt.Transaction_id IN ({_ids(transaction_ids)})")
    elif not include_old:           # stale items (years-old samples) stay out of the everyday list
        where.append("tt.TDate >= DATEADD(day, -365, GETDATE())")
    sql = f"""SELECT TOP {int(limit) + 1} tt.Transaction_id, tt.Token_id, tt.Status, tt.TDate,
                     LTRIM(RTRIM(tt.TokenName)) TokenName, LTRIM(RTRIM(tt.Token_Description)) Description,
                     LTRIM(RTRIM(tt.Display_SrNo)) SrNo, LTRIM(RTRIM(tt.Display_Name)) DisplayName,
                     tt.Project_id, LTRIM(RTRIM(p.ProjNm)) Project, tt.ToCat_Id, LTRIM(RTRIM(tc.Cat_Name)) Category,
                     ISNULL(tt.to_userid, 0) to_userid, tt.Map_Id, tt.GUID, tt.Ref_Id, tt.TokenType_ID,
                     LTRIM(RTRIM(tt.Remark)) Remark, LTRIM(RTRIM(ty.TokenType_Name)) Workflow, ty.DocType_Id,
                     LTRIM(RTRIM(fu.User_Name)) FromUser, LTRIM(RTRIM(tu.User_Name)) ToUser,
                     DATEDIFF(day, tt.TDate, GETDATE()) DaysWaiting
                FROM H2KAdmin.dbo.Token_Transaction tt
                LEFT JOIN H2KAdmin.dbo.Token_Types ty ON ty.TokenType_id = tt.TokenType_ID
                LEFT JOIN H2KAdmin.dbo.User_Category tc ON tc.Cat_Id = tt.ToCat_Id
                LEFT JOIN H2KAdmin.dbo.Users fu ON fu.USER_Id = tt.FromUser_Id
                LEFT JOIN H2KAdmin.dbo.Users tu ON tu.USER_Id = tt.to_userid
                LEFT JOIN HighriseEngineering.dbo.Project p ON p.ProjNo = tt.Project_id
               WHERE tt.Status IN (0, 3)
                 AND NOT EXISTS (SELECT 1 FROM H2KAdmin.dbo.Token_Transaction t2
                                  WHERE t2.Token_id = tt.Token_id AND t2.Transaction_id > tt.Transaction_id)
                 AND {' AND '.join(where)}
               ORDER BY {"" if uids is None else f"CASE WHEN tt.to_userid IN ({u}) THEN 0 ELSE 1 END, "}tt.TDate DESC"""
    return highrise_direct.rows(sql, DB, limit=int(limit) + 1)


def _map(map_id):
    return highrise_direct.rows(
        f"""SELECT tm.Map_Level, tm.To_CatID, LTRIM(RTRIM(c.Cat_Name)) Category,
                   ISNULL(tm.Doc_Mandatory, 0) Doc_Mandatory, ISNULL(tm.Allow_SendBack, 0) Allow_SendBack
              FROM H2KAdmin.dbo.Token_Map tm LEFT JOIN H2KAdmin.dbo.User_Category c ON c.Cat_Id = tm.To_CatID
             WHERE tm.Map_Id = {int(map_id)} ORDER BY tm.Map_Level""", DB, limit=60)


def _doc_count(item):
    r = highrise_direct.rows(
        f"""SELECT COUNT(*) n FROM H2KAdmin.dbo.Document_Log
             WHERE status = 0 AND entity_Type = {int(item.get('DocType_Id') or 0)}
               AND (entity_id = {int(item['Token_id'])} OR entity_id = {int(item.get('Ref_Id') or 0)})""", DB, limit=1)
    return int(r[0]["n"]) if r else 0


def _cats_of(uid):
    return {int(r["Cat_Id"]) for r in highrise_direct.rows(
        f"SELECT DISTINCT Cat_Id FROM H2KAdmin.dbo.Users_In_Cat WHERE User_Id = {int(uid)}", DB, limit=200)}


def _users_in_cat(cat):
    return highrise_direct.rows(
        f"""SELECT DISTINCT u.USER_Id uid, LTRIM(RTRIM(u.User_Name)) name FROM H2KAdmin.dbo.Users_In_Cat uic
              JOIN H2KAdmin.dbo.Users u ON u.USER_Id = uic.User_Id WHERE uic.Cat_Id = {int(cat)}""", DB, limit=50)


def _find_user(who):
    """A HighRise user by user name, or an employee name / code via the links."""
    w = str(who or "").strip()
    if not w:
        return None
    m = re.match(r"^[A-Za-z]{2}\d{6}$", w)
    if m:
        hits = [l for l in links() if l["code"] == w.upper()]
        hits = [{"uid": l["uid"], "name": l["user"]} for l in hits]
    else:
        safe = re.sub(r"[^A-Za-z0-9._ ]", "", w)[:40]
        hits = highrise_direct.rows(
            f"SELECT USER_Id uid, LTRIM(RTRIM(User_Name)) name FROM H2KAdmin.dbo.Users "
            f"WHERE LTRIM(RTRIM(User_Name)) = '{safe}'", DB, limit=5)
        if not hits:
            words = [x for x in re.split(r"[ .]+", safe) if len(x) >= 3][:2]
            if words:
                likes = " AND ".join(f"User_Name LIKE '%{x}%'" for x in words)
                hits = highrise_direct.rows(
                    f"SELECT USER_Id uid, LTRIM(RTRIM(User_Name)) name FROM H2KAdmin.dbo.Users WHERE {likes}", DB, limit=6)
    names = {h["name"].lower() for h in hits}
    if len(names) > 1:
        raise tasks.ScopeError("More than one HighRise user matches “%s”: %s. Say which." %
                               (w, ", ".join(sorted({h['name'] for h in hits}))))
    return hits[0] if hits else None


# ── planning one action ─────────────────────────────────────────────────────
def _plan(item, action, forward_to=None):
    """(to_cat, to_user, text) for one item, or raises ScopeError."""
    levels = _map(item["Map_Id"]) if item.get("Map_Id") else []
    cur = next((i for i, l in enumerate(levels) if int(l["To_CatID"] or 0) == int(item["ToCat_Id"] or 0)), None)
    if action == "close":
        return 0, 0, ("CLOSE the workflow (status Closed; for a WO / bill this rejects it back to the maker, "
                      "it does not approve it)")
    if action == "send_back":
        if cur is None:
            raise tasks.ScopeError(f"Item {item['Transaction_id']}: its current level is not on the workflow map, "
                                   "so it cannot be sent back from WhatsApp. Use forward_to to name who it goes to.")
        if not levels[cur]["Allow_SendBack"]:
            raise tasks.ScopeError(f"Item {item['Transaction_id']}: this level does not allow send back.")
        prev = levels[cur - 1]["Category"] if cur > 0 else "the creator"
        return 0, 0, f"send back to {prev}"
    # approve
    if forward_to:
        target = _find_user(forward_to)
        if not target:
            raise tasks.ScopeError(f"No HighRise user “{forward_to}”.")
        cats = _cats_of(target["uid"])
        on_map = [(i, l) for i, l in enumerate(levels) if int(l["To_CatID"] or 0) in cats]
        if not on_map:
            raise tasks.ScopeError(f"{target['name']} is not in any level of this workflow ({item['Workflow']}).")
        after = [x for x in on_map if cur is None or x[0] > cur]
        i, lvl = (after or on_map)[0]
        if lvl["Doc_Mandatory"] and not _doc_count(item):
            raise tasks.ScopeError(f"Item {item['Transaction_id']}: {lvl['Category']} needs a document attached. "
                                   "Attach it in HighRise first.")
        return int(lvl["To_CatID"]), int(target["uid"]), f"approve and send to {target['name']} ({lvl['Category']})"
    if cur is None:
        raise tasks.ScopeError(f"Item {item['Transaction_id']}: its current level is not on the workflow map. "
                               "Say who it goes to (forward_to).")
    if cur == len(levels) - 1:
        return 0, 0, "FINAL approval (last level: the document is approved in HighRise)"
    nxt = levels[cur + 1]
    if nxt["Doc_Mandatory"] and not _doc_count(item):
        raise tasks.ScopeError(f"Item {item['Transaction_id']}: the next level ({nxt['Category']}) needs a document "
                               "attached. Attach it in HighRise first.")
    users = _users_in_cat(nxt["To_CatID"])
    to_user = int(users[0]["uid"]) if len(users) == 1 else 0
    who = f" ({users[0]['name']})" if len(users) == 1 else ""
    return int(nxt["To_CatID"]), to_user, f"approve and send to the next level: {nxt['Category']}{who}"


def _show(item, ident):
    d = {"id": item["Transaction_id"], "workflow": item.get("Workflow"), "project": item.get("Project"),
         "no": item.get("SrNo") or None, "name": item.get("DisplayName") or None,
         "item": item.get("Description") or item.get("TokenName"),
         "from": item.get("FromUser"), "waiting_days": item.get("DaysWaiting"),
         "status": "returned to you" if item.get("Status") == 3 else "pending",
         "last_remark": (item.get("Remark") or "")[:200] or None, "level": item.get("Category")}
    if ident.get("for"):
        d["for_director"] = ident["for"]
    if ident.get("all"):
        d["waiting_for"] = item.get("ToUser") or item.get("Category")
    return {k: v for k, v in d.items() if v not in (None, "")}


def _ident_for(item, idents):
    """The asker's HighRise identity this item is waiting for (None if none)."""
    if int(item.get("to_userid") or 0):
        return next((i for i in idents if i["uid"] == int(item["to_userid"])), None)
    for i in idents:
        if int(item["ToCat_Id"] or 0) in _cats_of(i["uid"]):
            return i
    return None


# ── tools ───────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "highrise_inbox",
     "description": "The asker's HighRise workflow inbox (and their Director's, for an EA): items waiting for "
                    "their approval -- WO, PO, indent, supply / service / admin bills and others -- with id, "
                    "workflow, project, document no, party / item, who sent it, days waiting, last remark.",
     "input_schema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["all", "wo", "po", "indent", "bill"]},
         "project": {"type": "string", "description": "Part of the project name, optional."},
         "include_old": {"type": "boolean", "description": "Also items waiting more than a year."}}},
     "who": linked},
    {"name": "highrise_prepare_action",
     "description": "Prepare approve / send back / close of HighRise workflow items (ids from highrise_inbox, "
                    "up to 10, same action). Shows what will happen; runs only after the asker's YES.",
     "input_schema": {"type": "object", "properties": {
         "transaction_ids": {"type": "array", "items": {"type": "integer"}},
         "action": {"type": "string", "enum": ["approve", "send_back", "close"]},
         "remark": {"type": "string"},
         "forward_to": {"type": "string", "description": "HighRise user name, employee code or name, only "
                                                         "when the asker says who it goes to."}},
         "required": ["transaction_ids", "action"]},
     "who": linked},
]


def _require_configured():
    if not highrise_direct.configured():
        raise tasks.ScopeError("HighRise is not connected to the bot just now.")


def run(scope, phone, name, args, state):
    _require_configured()
    idents = identities(scope)
    is_full = full(scope)
    if not idents and not is_full:
        raise tasks.ScopeError("You are not linked to a HighRise user yet. Ask the bot owner to link you.")
    uids = None if is_full else [i["uid"] for i in idents]
    if name != "highrise_inbox" and view_only(scope):
        raise tasks.ScopeError("HighRise is view only for you: you can see every item but not approve, "
                               "send back, close or enter anything in HighRise.")
    if name == "highrise_inbox":
        kind = (args.get("kind") or "all").lower()
        rows = _inbox(uids, kind, args.get("project") or "", include_old=bool(args.get("include_old")))
        out = []
        for r in rows[:MAX_LIST]:
            ident = _ident_for(r, idents) if idents else None
            out.append(_show(r, ident or {"all": True, "for": ""}))
        acting = sorted({i["user"] + (f" (for {i['for']})" if i["for"] else "") for i in idents})
        if is_full:
            acting.append("full ERP access: every pending item" +
                          ("" if any(not i["for"] for i in idents) else
                           " (view only: you have no HighRise user of your own to act as)"))
        return {"highrise_users": acting, "count": len(out), "more": len(rows) > MAX_LIST, "items": out,
                "note": "Ids are workflow step ids for highrise_prepare_action."}
    if name == "highrise_prepare_action":
        action = (args.get("action") or "").lower()
        if action not in ACTIONS_STATUS:
            raise tasks.ScopeError("Action must be approve, send_back or close.")
        ids = []
        for x in args.get("transaction_ids") or []:
            try:
                ids.append(int(x))
            except (TypeError, ValueError):
                continue
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise tasks.ScopeError("Which items? List them first with highrise_inbox.")
        if len(ids) > MAX_BATCH:
            raise tasks.ScopeError(f"At most {MAX_BATCH} items at a time.")
        remark = re.sub(r"\s+", " ", str(args.get("remark") or "")).strip()[:600]
        if action in ("send_back", "close") and not remark:
            raise tasks.ScopeError("A remark is needed to send back or close: what should they know?")
        rows = {int(r["Transaction_id"]): r for r in _inbox(uids, transaction_ids=ids, limit=MAX_BATCH)}
        missing = [i for i in ids if i not in rows]
        if missing:
            raise tasks.ScopeError(f"Not waiting for you in HighRise (or already done): {', '.join(map(str, missing))}.")
        steps, lines = [], []
        for t in ids:
            item = rows[t]
            ident = _ident_for(item, idents)
            if not ident and is_full:
                ident = next(({**i, "full": True} for i in idents if not i["for"]), None)
                if not ident:
                    raise tasks.ScopeError("You have full ERP access but no HighRise user of your own to act as. "
                                           "Ask for a HighRise user to be created and linked to your code.")
            if not ident:
                raise tasks.ScopeError(f"Item {t} is not waiting for you.")
            to_cat, to_user, what = _plan(item, action, args.get("forward_to"))
            steps.append({"tid": t, "uid": ident["uid"], "user": ident["user"], "for": ident["for"],
                          "full": bool(ident.get("full")),
                          "to_cat": to_cat, "to_user": to_user, "guid": int(item.get("GUID") or 504),
                          "status": ACTIONS_STATUS[action], "action": action})
            desc = item.get("Description") or item.get("TokenName") or ""
            lines.append(f"• {item.get('Workflow') or ''} – {item.get('Project') or ''} – {desc[:140]}\n"
                         f"  → {what}" + (f" (as {ident['user']} for {ident['for']})" if ident["for"] else "") +
                         (f" (full access, as your HighRise user {ident['user']}; it was waiting for "
                          f"{item.get('ToUser') or item.get('Category')})" if ident.get("full") else ""))
        me = scope.me or {}
        summary = (f"HighRise: {action.replace('_', ' ').upper()} {len(steps)} item(s)\n" + "\n".join(lines) +
                   (f"\nRemark: {remark}" if remark else "") + "\nReply YES to do this in HighRise (live), NO to cancel.")
        params = {"steps": steps, "remark": remark, "by": me.get("name") or "", "code": me.get("emp_code") or ""}
        return features.propose(phone, NAME, "act", params, summary, me)
    raise tasks.ScopeError("Unknown HighRise workflow request.")


# ── the confirmed write ─────────────────────────────────────────────────────
def _act(params, actor, phone):
    _require_configured()
    scope = tasks.Scope(actor, [actor.get("emp_code")]) if isinstance(actor, dict) else None
    if scope and view_only(scope):
        return "HighRise is view only for you: nothing was done."
    idents = identities(scope) if scope else []
    is_full = bool(scope) and full(scope)
    by_uid = {i["uid"]: i for i in idents}
    results = []
    for s in params.get("steps") or []:
        tid = int(s["tid"])
        ident = by_uid.get(int(s["uid"]))
        if not ident:
            results.append(f"✗ {tid}: you are no longer linked to that HighRise user.")
            continue
        rows = _inbox(None if s.get("full") and is_full else [ident["uid"]], transaction_ids=[tid], limit=1)
        if not rows:
            results.append(f"✗ {tid}: no longer waiting (someone acted on it already).")
            continue
        item = rows[0]
        tag = f"[WhatsApp: {params.get('by') or ''} {params.get('code') or ''}" + \
              (f" for {ident['for']}" if ident["for"] else "") + (", full access" if s.get("full") else "") + "]"
        remark = ((params.get("remark") or ("Approved" if s["action"] == "approve" else "")) + " " + tag).strip()
        try:
            highrise_direct.token_process(tid, int(s["status"]), ident["user"], remark,
                                          to_cat=int(s["to_cat"]), to_user=int(s["to_user"]),
                                          guid=int(item.get("GUID") or s.get("guid") or 504))
        except highrise_direct.HighRiseError as exc:
            results.append(f"✗ {item.get('SrNo') or tid}: {exc}")
            continue
        after = highrise_direct.rows(
            f"""SELECT TOP 1 tt.Status, LTRIM(RTRIM(c.Cat_Name)) Category, LTRIM(RTRIM(u.User_Name)) ToUser
                  FROM H2KAdmin.dbo.Token_Transaction tt
                  LEFT JOIN H2KAdmin.dbo.User_Category c ON c.Cat_Id = tt.ToCat_Id
                  LEFT JOIN H2KAdmin.dbo.Users u ON u.USER_Id = tt.to_userid
                 WHERE tt.Token_id = {int(item['Token_id'])} ORDER BY tt.Transaction_id DESC""", DB, limit=1)
        a = after[0] if after else {}
        label = f"{item.get('Workflow') or ''} {item.get('SrNo') or ''} {item.get('DisplayName') or ''}".strip()
        if a and int(a.get("Status") or 0) in (0, 3) and a.get("Category"):
            results.append(f"✓ {label}: now with {a['Category']}" + (f" ({a['ToUser']})" if a.get("ToUser") else ""))
        else:
            results.append(f"✓ {label}: done ({ {1: 'approved', 2: 'sent back', 4: 'closed'}.get(int(s['status'])) })")
    return "HighRise:\n" + "\n".join(results)


ACTIONS = {"act": _act}
