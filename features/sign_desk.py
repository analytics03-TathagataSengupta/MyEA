"""
Sign Desk on WhatsApp: the portal's document signing desk
(New Intrasite V2/sign_desk.py, page /sign_desk, wired in APP.py:39438).

Portal flow (sign_desk.py:1-24): any employee sends a PDF (or phone photos)
for a Reporting Doer's signature; the Reporting Doer's EA / PA
(PC_DIRECTOR_EAS) reviews it and sends it for signature or returns it with
remarks; the Reporting Doer signs or rejects with remarks. Statuses:
ea -> director -> approved | rejected, ea -> returned, open -> withdrawn.

What the bot does, and what stays in the portal:
  * lists (to sign / to review as EA / sent by me) with the portal's own
    visibility (api_requests, sign_desk.py:904 and _can_see :386);
  * sends the document itself (original / current / signed copy) like
    api_file (:950), only to someone who may see the request;
  * EA "send for signature" / "return", signer "reject", sender "withdraw":
    the same checks, UPDATEs and statuses as _decide (:1086), the same
    hash-chained audit rows (_audit :281), and the same follow-ups: a
    "view & sign" WhatsApp link for the signer on forward (_whatsapp_signer
    :572), the Pamela notice on Yashaswi Shroff's files (_notify_pamela :720);
  * SIGNING stays in the portal. Approving needs the signer's saved
    signature stamped onto the PDF in the browser (pdf-lib, plus a
    certificate page), the privacy-notice consent and the file-hash check
    (basedOn == work_hash, :1121): there is no server-side signing path to
    mirror. The bot gives the portal link, or (on request, confirmed) a
    fresh private "view & sign" link exactly as the portal's own WhatsApp
    message carries (sign_desk_wa_link, wa_open :808);
  * a new request from the asker's last WhatsApp file (PDF, or one photo
    made into a one-page PDF like the portal's buildSourcePdf), with the
    portal's server-side default placement "last" (api_create :1052: any
    placement other than mark / every / initials is "last"; no coordinates
    needed). Marking an exact spot stays in the portal.

Mail: the portal mails through its Gmail token (_mail :455). The bot cannot
send that mail; it WhatsApps the same people instead (noted in the report).
"""

import hashlib
import io
import json
import logging
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta

import access
import config
import features
import tasks

log = logging.getLogger("features.sign_desk")

NAME = "sign_desk"
DB = "alcovedb_2024"
NOTICE_VERSION = "2026-10-16"             # sign_desk.py:42
MAX_UPLOAD = 25 * 1024 * 1024             # sign_desk.py:40
S3_DIR = "sign_desk"                      # sign_desk.py:43
OPEN = ("ea", "director")                 # sign_desk.py:44
WA_LINK_HOURS = 72                        # sign_desk.py:563
# QUALITY_SUPERADMIN (APP.py:3261), passed to sign_desk.init as admins (APP.py:39446)
ADMINS = {"AR000623", "AR000367", "AR000773", "AR002252", "AR002251", "AR000979"}
# _notify_pamela (sign_desk.py:688-690)
PAMELA_WATCH_SIGNER = "AR000979"
PAMELA_NOTIFY_CODE = "AR002183"
BOT_UA = "Executive Assistant (WhatsApp bot)"

STATUS_LABEL = {"ea": "waiting for EA review", "director": "waiting for signature",
                "approved": "signed", "rejected": "rejected by the signer",
                "returned": "returned by the EA", "withdrawn": "withdrawn"}
_REF = re.compile(r"^AS-\d{8}-[A-Z0-9]{4}$")
_FID = re.compile(r"^[0-9a-f]{32}$")
_IMG_EXT = {"jpg", "jpeg", "png"}

PROMPT = """- Sign Desk (document signing): signdesk_list for "documents waiting for me" (to sign / to review as EA / sent by me), signdesk_get for one request (and its PDF). Signing itself happens in the portal: give the link, or prepare_signdesk_sign_link for a private one-tap "view & sign" link.
- EA: prepare_signdesk_review (send for signature / return with remarks). Signer: prepare_signdesk_reject (remarks required). Sender: prepare_signdesk_withdraw. New request: the asker sends the PDF or a photo on WhatsApp, then prepare_signdesk_submit (signer defaults to their own Reporting Doer)."""


# ── who is who (sign_desk.py:176-230, over access.py's copy of the portal maps) ──
def _codes_of(code):
    """Every code the same Reporting Doer holds (_codes_of, sign_desk.py:176)."""
    code = str(code or "").strip().upper()
    n = access.PC_DIRECTORS.get(code)
    return {c for c, v in access.PC_DIRECTORS.items() if v == n} if n else ({code} if code else set())


def _eas_of(director_code):
    """EA / PA codes of a Reporting Doer (_eas_of, sign_desk.py:184)."""
    group = _codes_of(director_code)
    return sorted({ea for ea, ds in access.PC_DIRECTOR_EAS.items() if group & {d.upper() for d in ds}})


def _ea_scope(codes):
    """Reporting-Doer codes whose files these codes handle as EA (_ea_scope :191)."""
    out = set()
    for me in codes:
        for d in access.PC_DIRECTOR_EAS.get(me, ()) or ():
            out |= _codes_of(d)
    return out


def _mine(scope):
    return {scope.me["emp_code"], *scope.me.get("aliases", [])}


def _is_admin(codes):
    return bool(set(codes) & ADMINS)


def _is_ea(scope):
    return bool(_mine(scope) & set(access.PC_DIRECTOR_EAS))


def _can_see(codes, r):
    """_can_see (sign_desk.py:386) for the asker's code(s)."""
    codes = set(codes)
    d = r.get("director_code")
    return bool(_is_admin(codes) or str(r.get("sender_code") or "").upper() in codes
                or codes & _codes_of(d) or codes & set(_eas_of(d)))


_DIRS = {"at": 0.0, "list": []}
_ACTIVE = "UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE'"


def _directors():
    """Every Reporting Doer (distinct Reporting_DOER_id of active staff), one per
    person, with the active code they sign under (_directors, sign_desk.py:198).
    5-minute cache like the portal's _people()."""
    if time.time() - _DIRS["at"] < 300 and _DIRS["list"]:
        return _DIRS["list"]
    rows = tasks._q(f"SELECT DISTINCT UPPER(TRIM(Reporting_DOER_id)) AS c FROM {DB}.Employee_Master "
                    f"WHERE {_ACTIVE} AND COALESCE(TRIM(Reporting_DOER_id),'') <> ''", limit=3000)
    rdoers = {r["c"] for r in rows if tasks._CODE_RE.match(str(r.get("c") or ""))}
    every = set()
    for c in rdoers:
        every |= _codes_of(c)
    info = {}
    if every:
        for r in tasks._q(f"SELECT Emp_Code, Person_Accountable AS name, Designation, STATUS "
                          f"FROM {DB}.Employee_Master WHERE Emp_Code IN ({tasks._in_list(every)})",
                          limit=len(every) * 3 + 10):
            code = str(r.get("Emp_Code") or "").strip().upper()
            active = str(r.get("STATUS") or "").strip().upper() != "INACTIVE"
            if code in info and info[code]["active"] and not active:
                continue
            info[code] = {"name": (r.get("name") or code).strip(), "active": active,
                          "designation": (r.get("Designation") or "").strip()}
    seen, out = set(), []
    for code in sorted(rdoers, key=lambda c: info.get(c, {}).get("name", c).lower()):
        group = frozenset(_codes_of(code))
        if group in seen:
            continue
        seen.add(group)
        primary = next((c for c in sorted(group) if info.get(c, {}).get("active")), code)
        out.append({"code": primary, "name": info.get(primary, {}).get("name", primary),
                    "designation": info.get(primary, {}).get("designation", ""), "group": set(group)})
    _DIRS.update(at=time.time(), list=out)
    return out


def _is_director(codes):
    return any(set(codes) & d["group"] for d in _directors())


# ── helpers ────────────────────────────────────────────────────────────────
def _link(ref=None):
    """The portal page; #req= opens the request (sign_desk.html:388)."""
    return f"{config.INTRASITE_URL}/sign_desk" + (f"#req={ref}" if ref else "")


def _ref(x):
    r = str(x or "").strip().upper()
    if not _REF.match(r):
        raise tasks.ScopeError("Give the Sign Desk reference exactly, e.g. AS-20261209-E6LV.")
    return r


def _fmt(v, with_time=True):
    if v in (None, ""):
        return ""
    if isinstance(v, (datetime, date)):
        d = v
    else:
        try:
            d = datetime.fromisoformat(str(v).replace("Z", ""))
        except ValueError:
            return str(v)
    if isinstance(d, datetime) and with_time:
        return d.strftime("%d %b %Y %H:%M")
    return d.strftime("%d %b %Y")


_COLS = ("id, subject, remarks, due_date, sender_code, director_code, status, placement, file_name, "
         "page_count, file_id, work_id, final_id, ea_code, ea_remarks, ea_at, director_remarks, "
         "director_at, prev_id, created_at, updated_at")


def _load(ref):
    rows = tasks._q(f"SELECT {_COLS} FROM {DB}.sign_desk_request WHERE id = '{_ref(ref)}'", limit=1)
    return rows[0] if rows else None


def _view(r, names):
    n = lambda c: names.get(str(c or "").upper(), c) if c else ""
    out = {"ref": r["id"], "subject": r.get("subject"), "status": STATUS_LABEL.get(r["status"], r["status"]),
           "from": n(r.get("sender_code")), "signer": n(r.get("director_code")),
           "sent_on": _fmt(r.get("created_at")), "needed_by": _fmt(r.get("due_date"), False),
           "document": f"{r.get('file_name') or ''} ({r.get('page_count') or '?'} pages)",
           "remarks": r.get("remarks") or "", "ea": n(r.get("ea_code")),
           "ea_remarks": r.get("ea_remarks") or "", "signer_remarks": r.get("director_remarks") or "",
           "decided_on": _fmt(r.get("director_at")), "link": _link(r["id"])}
    eas = _eas_of(r.get("director_code"))
    if r["status"] == "ea" and eas:
        out["with_ea"] = ", ".join(n(e) for e in eas)
    return {k: v for k, v in out.items() if v not in ("", None)}


def _names(rows, extra=()):
    codes = set(extra)
    for r in rows:
        for k in ("sender_code", "director_code", "ea_code"):
            c = str(r.get(k) or "").strip().upper()
            if tasks._CODE_RE.match(c):
                codes.add(c)
        for e in _eas_of(r.get("director_code")):
            codes.add(e)
    return tasks.names_for(sorted(codes)) if codes else {}


# ── reads ──────────────────────────────────────────────────────────────────
def _list(scope, box):
    mine = _mine(scope)
    signer_codes = set()
    for c in mine:
        signer_codes |= _codes_of(c)
    ea_for = _ea_scope(mine)
    base = f"SELECT {_COLS} FROM {DB}.sign_desk_request WHERE "
    out = {}
    if box in ("waiting", "to_sign"):
        out["to_sign"] = tasks._q(base + f"status = 'director' AND director_code IN ({tasks._in_list(signer_codes)}) "
                                  "ORDER BY created_at", limit=60)
    if box in ("waiting", "to_review") and ea_for:
        out["to_review_as_ea"] = tasks._q(base + f"status = 'ea' AND director_code IN ({tasks._in_list(ea_for)}) "
                                          "ORDER BY created_at", limit=60)
    if box in ("waiting", "sent"):
        lim = 15 if box == "waiting" else 40
        out["sent_by_me"] = tasks._q(base + f"sender_code IN ({tasks._in_list(mine)}) ORDER BY created_at DESC",
                                     limit=lim)
    if box == "all_open":
        if not (_is_admin(mine) or scope.all_access):
            raise tasks.ScopeError("Only Sign Desk administrators see every request.")
        out["all_open"] = tasks._q(base + "status IN ('ea','director') ORDER BY created_at", limit=100)
    if box == "signed_by_me":
        out["signed_or_rejected_by_me"] = tasks._q(
            base + f"status IN ('approved','rejected') AND director_code IN ({tasks._in_list(signer_codes)}) "
            "ORDER BY director_at DESC", limit=30)
    rows = [r for v in out.values() for r in v]
    names = _names(rows)
    res = {k: [_view(r, names) for r in v if scope.all_access or _can_see(mine, r)] for k, v in out.items()}
    res["portal"] = _link()
    if box == "waiting":
        res["note"] = ("'sent_by_me' shows the latest 15; ask for box=sent for more. "
                       "Signing is done in the portal (link per request).")
    return res


def _get(scope, args, state):
    r = _load(args.get("ref"))
    mine = _mine(scope)
    if not r or not (scope.all_access or _can_see(mine, r)):
        raise tasks.ScopeError("Request not found (or it is not yours to see).")   # api_requests / 404
    names = _names([r])
    out = _view(r, names)
    me_signer = bool(mine & _codes_of(r["director_code"]))
    if r["status"] == "director" and me_signer:
        out["to_sign"] = ("Open the link (sign in) or ask for a private one-tap view & sign link "
                          "(prepare_signdesk_sign_link). You can reject here with remarks.")
    if r["status"] == "ea" and mine & set(_eas_of(r["director_code"])):
        out["your_turn"] = "As EA: send it for signature or return it with remarks (prepare_signdesk_review)."
    ev = tasks._q(f"SELECT at, actor_code, action, note FROM {DB}.sign_desk_audit WHERE req_id = '{r['id']}' "
                  f"AND action IN ('created','forwarded','returned','approved','rejected','withdrawn') ORDER BY id",
                  limit=30)
    if ev:
        an = tasks.names_for(sorted({e["actor_code"] for e in ev if tasks._CODE_RE.match(str(e.get("actor_code") or ""))}))
        out["history"] = [f"{_fmt(e.get('at'))} {an.get(e.get('actor_code'), e.get('actor_code') or 'System')}: "
                          f"{e.get('action')}" + (f" - {e['note']}" if e.get("note") else "") for e in ev]
    send = (args.get("send") or "none").lower()
    if send != "none":
        which = {"signed": "final_id", "current": "work_id", "original": "file_id"}.get(send)
        if send == "auto":
            which = "final_id" if r.get("final_id") else "work_id"
        fid = str(r.get(which) or "") if which else ""
        if not _FID.match(fid):
            raise tasks.ScopeError("There is no signed copy yet." if send == "signed" else "No such file on this request.")
        if len(state["files"]) >= 5:
            out["file"] = "Not attached: five files already in this answer."
        else:
            import attachments
            try:
                data, _, _ = attachments.fetch("intrasite", f"{S3_DIR}/{fid}.pdf")
            except attachments.AttachmentError as exc:
                raise tasks.ScopeError(str(exc))
            base = re.sub(r"[^A-Za-z0-9 ._()-]", "_", r.get("file_name") or "document.pdf")
            if not base.lower().endswith(".pdf"):
                base += ".pdf"
            fname = (f"SIGNED_{r['id']}_" if which == "final_id" else f"{r['id']}_") + base
            state["files"].append((data, fname, "application/pdf"))
            out["file"] = f"Attached: {fname}"
    return out


# ── propose (checks as in _decide, sign_desk.py:1086) ─────────────────────
def _ext_of(ref):
    rows = tasks._q(f"SELECT kind, ref FROM {DB}.sign_desk_ext WHERE req_id = '{_ref(ref)}'", limit=1)
    return rows[0] if rows else None


def _prepare_decide(scope, phone, args, action):
    me = scope.me["emp_code"]
    ref = _ref(args.get("ref"))
    remarks = str(args.get("remarks") or "").strip()[:1500]
    r = _load(ref)
    if not r or not _can_see({me}, r):
        raise tasks.ScopeError("Request not found.")
    if r["status"] not in OPEN:
        raise tasks.ScopeError(f"{ref} was withdrawn or already decided ({STATUS_LABEL.get(r['status'], r['status'])}).")
    is_ea = me in _eas_of(r["director_code"])
    is_dir = me in _codes_of(r["director_code"])
    if action == "forward" and not (r["status"] == "ea" and is_ea):
        raise tasks.ScopeError("Only the EA can send this for signature.")
    if action == "return":
        if not (r["status"] == "ea" and is_ea):
            raise tasks.ScopeError("Only the EA can return this.")
        if not remarks:
            raise tasks.ScopeError("Remarks are required to return a file: what should the sender change?")
    if action == "reject":
        if not (r["status"] == "director" and is_dir):
            raise tasks.ScopeError("It isn't your turn to decide on this.")
        if not remarks:
            raise tasks.ScopeError("Remarks are required to reject: why is it rejected?")
        if _ext_of(ref):
            raise tasks.ScopeError("This document belongs to a workflow (e.g. a Purchase FMS step) and its "
                                   f"decision also completes that step: reject it in the portal: {_link(ref)}")
    if action == "withdraw" and me != r["sender_code"]:
        raise tasks.ScopeError("Only the sender can withdraw this.")
    names = _names([r])
    head = f"{ref}: {r['subject']} (from {names.get(r['sender_code'], r['sender_code'])}, " \
           f"for {names.get(r['director_code'], r['director_code'])})"
    verb = {"forward": "Send for signature", "return": "Return to the sender",
            "reject": "Reject", "withdraw": "Withdraw"}[action]
    summary = f"Sign Desk - {verb}\n{head}" + (f"\nRemarks: {remarks}" if remarks else "")
    if action == "forward":
        summary += "\nThe signer gets a WhatsApp with the file and a private view & sign link."
    return features.propose(phone, NAME, "decide", {"ref": ref, "action": action, "remarks": remarks},
                            summary, me)


def _prepare_sign_link(scope, phone, args):
    me = scope.me["emp_code"]
    ref = _ref(args.get("ref"))
    r = _load(ref)
    if not r or not _can_see({me}, r):
        raise tasks.ScopeError("Request not found.")
    if r["status"] != "director" or me not in _codes_of(r["director_code"]):
        raise tasks.ScopeError(f"{ref} is not waiting for your signature "
                               f"({STATUS_LABEL.get(r['status'], r['status'])}).")
    return features.propose(phone, NAME, "sign_link", {"ref": ref},
                            f"Send you a private view & sign link for {ref}: {r['subject']}? "
                            f"It opens only this document, signed in as you, for {WA_LINK_HOURS} hours.", me)


def _media_kind(m):
    name = (m.get("name") or "").lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    typ = str((m.get("msg") or {}).get("type") or "").lower()
    if ext == "pdf":
        return "pdf"
    if ext in _IMG_EXT or typ == "image":
        return "image"
    return None


def _own_rdoer(code):
    rows = tasks._q(f"SELECT Reporting_DOER_id FROM {DB}.Employee_Master WHERE Emp_Code = '{tasks._code(code)}' "
                    f"AND {_ACTIVE}", limit=1)
    return str((rows[0] if rows else {}).get("Reporting_DOER_id") or "").strip().upper()


def _pick_signer(scope, who):
    dirs = _directors()
    w = str(who or "").strip()
    if not w:
        own = _own_rdoer(scope.me["emp_code"])
        d = next((d for d in dirs if own and own in d["group"]), None)  # page(): defaultDirector (:882)
        if not d:
            raise tasks.ScopeError("You have no Reporting Doer on record: say who should sign.")
        return d
    up = w.upper()
    if tasks._CODE_RE.match(up):
        hits = [d for d in dirs if up in d["group"]]
    else:
        words = [x for x in re.sub(r"[^a-z ]", " ", w.lower()).split() if x]
        hits = [d for d in dirs if words and all(x in d["name"].lower() for x in words)]
    if not hits:
        raise tasks.ScopeError(f"'{w}' is not a Reporting Doer who signs on Sign Desk.")  # api_create :1043
    if len(hits) > 1:
        raise tasks.ScopeError("More than one signer matches: " + ", ".join(f"{d['name']} ({d['code']})" for d in hits[:8]))
    return hits[0]


def _consented(code, cur=None):
    sql = f"SELECT consent_at, consent_version FROM {DB}.sign_desk_profile WHERE emp_code = %s"
    if cur is not None:
        cur.execute(sql, (code,))
        p = cur.fetchone()
    else:
        rows = tasks._q(sql.replace("%s", f"'{tasks._code(code)}'"), limit=1)
        p = rows[0] if rows else None
    return bool(p and p.get("consent_at") and p.get("consent_version") == NOTICE_VERSION)


def _prepare_submit(scope, phone, args):
    import actions
    me = scope.me["emp_code"]
    if not _consented(me):                                   # _require_consent (api_create :1032)
        raise tasks.ScopeError("First accept the Sign Desk privacy notice once in the portal "
                               f"({_link()}), then ask again.")
    m = actions._media(phone)
    if not m:
        raise tasks.ScopeError("Send the document on WhatsApp first (a PDF, or a photo of a one-page "
                               "document), then ask again.")
    kind = _media_kind(m)
    if not kind:
        raise tasks.ScopeError("Only a PDF or a photo (JPG / PNG) can go to Sign Desk.")
    subject = str(args.get("subject") or "").strip()[:140]
    if not subject:
        raise tasks.ScopeError("Give the request a subject.")
    remarks = str(args.get("remarks") or "").strip()[:1500]
    due = str(args.get("due_date") or "").strip()
    if due:
        try:
            due = datetime.strptime(due, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            raise tasks.ScopeError("The 'needed by' date must be YYYY-MM-DD.")
    placement = str(args.get("placement") or "last").strip().lower()
    if placement == "mark":
        raise tasks.ScopeError(f"Marking the exact spot needs the portal: {_link()}. On WhatsApp the "
                               "signature can go on the last page, every page, or initials on each page.")
    if placement not in ("last", "every", "initials"):
        placement = "last"
    d = _pick_signer(scope, args.get("signer"))
    prev = str(args.get("revision_of") or "").strip().upper() or None
    if prev:
        pr = _load(prev)
        if not pr or pr["sender_code"] != me:                # api_create :1047
            prev = None
    eas = _eas_of(d["code"])
    names = tasks.names_for(eas) if eas else {}
    where = {"last": "last page", "every": "every page", "initials": "initials on each page + full signature on the last"}
    lines = [f"Sign Desk - new request", f"Subject: {subject}",
             f"Document: the {'PDF' if kind == 'pdf' else 'photo (made into a one-page PDF)'} you sent ({m.get('name')})",
             f"Signer: {d['name']} ({d['code']})",
             ("Review first by EA: " + ", ".join(names.get(e, e) for e in eas)) if eas else "No EA: goes straight to the signer",
             f"Signature: {where[placement]}"]
    if due:
        lines.append(f"Needed by: {due}")
    if remarks:
        lines.append(f"Remarks: {remarks}")
    if prev:
        lines.append(f"Revision of {prev}")
    params = {"subject": subject, "remarks": remarks, "due": due or None, "director": d["code"],
              "placement": placement, "prev": prev, "kind": kind, "media_at": m.get("at"),
              "name": m.get("name") or ""}
    return features.propose(phone, NAME, "submit", params, "\n".join(lines), me)


# ── run ────────────────────────────────────────────────────────────────────
def run(scope, phone, name, args, state):
    if name == "signdesk_list":
        return _list(scope, (args.get("box") or "waiting").lower())
    if name == "signdesk_get":
        return _get(scope, args, state)
    if name == "prepare_signdesk_review":
        act = (args.get("action") or "").lower()
        if act not in ("forward", "return"):
            raise tasks.ScopeError("action must be forward (send for signature) or return.")
        return _prepare_decide(scope, phone, args, act)
    if name == "prepare_signdesk_reject":
        return _prepare_decide(scope, phone, args, "reject")
    if name == "prepare_signdesk_withdraw":
        return _prepare_decide(scope, phone, args, "withdraw")
    if name == "prepare_signdesk_sign_link":
        return _prepare_sign_link(scope, phone, args)
    if name == "prepare_signdesk_submit":
        return _prepare_submit(scope, phone, args)
    raise tasks.ScopeError("Unknown Sign Desk tool.")


# ── writes (only from ACTIONS, after the asker's YES) ─────────────────────
def _now():
    return tasks.now().replace(microsecond=0)


def _canon(e):
    return json.dumps(e, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _audit(cur, actor, action, req_id=None, note=""):
    """One row of the hash-chained audit, computed exactly like sign_desk._audit
    (:281): sha256(prev_hash + canonical JSON of at/actor/action/req/note/ip).
    The named lock is held to the end of the transaction: writes.tx() commits,
    then closes the connection, which releases it, so the next writer reads
    this row as the chain's last."""
    cur.execute("SELECT GET_LOCK('sign_desk_audit', 10) AS l")
    got = cur.fetchone()
    if got is not None and not (got.get("l") if isinstance(got, dict) else got[0]):
        import writes
        raise writes.WriteError("Sign Desk is busy; please try again in a moment.")
    cur.execute(f"SELECT hash FROM {DB}.sign_desk_audit ORDER BY id DESC LIMIT 1 FOR UPDATE")
    row = cur.fetchone()
    prev = row["hash"] if row else "GENESIS"
    at = tasks.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:23]
    e = {"at": at, "actor": actor, "action": action, "req": req_id, "note": (note or "")[:400], "ip": ""}
    h = hashlib.sha256((prev + _canon(e)).encode()).hexdigest()
    cur.execute(f"INSERT INTO {DB}.sign_desk_audit (at, actor_code, action, req_id, note, ip, ua, prev_hash, hash) "
                f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", (at, actor, action, req_id, e["note"], "", BOT_UA, prev, h))
    return h


def _norm_phone(raw):
    """sign_desk._norm_phone (:700)."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10 and digits[0] in "6789":
        digits = "91" + digits
    return digits if 11 <= len(digits) <= 15 else ""


def _phone_of(cur, code):
    """The signer's number like sign_desk._phone_of (:572): official mobile
    first, then Whatsapp / Contact_number; active rows and the exact code first."""
    codes = sorted(_codes_of(code) | {str(code).upper()})
    cur.execute(f"SELECT Emp_Code, Mobile_Official, Whatsapp, Contact_number, STATUS FROM {DB}.Employee_Master "
                f"WHERE UPPER(TRIM(Emp_Code)) IN ({','.join(['%s'] * len(codes))})", codes)
    rows = list(cur.fetchall() or [])
    rows.sort(key=lambda r: (str(r.get("STATUS") or "").upper() == "INACTIVE",
                             str(r.get("Emp_Code") or "").upper() != str(code).upper()))
    for r in rows:
        for v in (r.get("Mobile_Official"), r.get("Whatsapp"), r.get("Contact_number")):
            if len(re.sub(r"\D", "", str(v or ""))) >= 10:
                return _norm_phone(v) or re.sub(r"\D", "", str(v))
    return ""


def _new_wa_link(cur, r, signer, phone, actor, detail=None):
    """A view & sign link row exactly like _whatsapp_signer (:590): only the
    token's sha256 is stored; the link works WA_LINK_HOURS or until decided.
    `detail` as the portal's EA copy row (:612, "EA copy to <code>")."""
    token = secrets.token_urlsafe(32)
    now = _now()
    th = hashlib.sha256(token.encode()).hexdigest()
    if detail is None:
        cur.execute(f"INSERT INTO {DB}.sign_desk_wa_link (token_hash, req_id, signer_code, phone, created_at, "
                    f"expires_at) VALUES (%s,%s,%s,%s,%s,%s)",
                    (th, r["id"], signer, phone, now, now + timedelta(hours=WA_LINK_HOURS)))
    else:
        cur.execute(f"INSERT INTO {DB}.sign_desk_wa_link (token_hash, req_id, signer_code, phone, created_at, "
                    f"expires_at, detail) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (th, r["id"], signer, phone, now, now + timedelta(hours=WA_LINK_HOURS), str(detail)[:500]))
    return f"{config.INTRASITE_URL}/sign_desk/wa/{token}", th


def _signer_caption(r, names, link):
    """The portal's WhatsApp caption to the signer (_whatsapp_signer :597)."""
    lines = ["*Sign Desk - for your signature*", "", f"*{r['subject']}*  ({r['id']})",
             f"From: {names.get(r['sender_code'], r['sender_code'])}"]
    if r.get("ea_code"):
        lines.append(f"Checked by: {names.get(r['ea_code'], r['ea_code'])}"
                     + (f" - {r['ea_remarks']}" if r.get("ea_remarks") else ""))
    if r.get("remarks"):
        lines.append(f"Remarks: {str(r['remarks'])[:300]}")
    if r.get("due_date"):
        lines.append(f"Needed by: {_fmt(r['due_date'], False)}")
    lines += ["", "View and sign (or reject) here:", link, "",
              f"The link is only for you and works for {WA_LINK_HOURS} hours."]
    return "\n".join(lines)


def _send_signer(r, names, phone, link, th):
    """PDF + caption to the signer (the portal sends from Pamela's gateway; the
    bot sends from its own number), then the link alone if the PDF fails.
    The result is written back to sign_desk_wa_link like _flush_wa_results."""
    import whatsapp
    import writes
    caption = _signer_caption(r, names, link)
    ok, detail = False, ""
    try:
        import attachments
        data, _, _ = attachments.fetch("intrasite", f"{S3_DIR}/{r['work_id']}.pdf")
        fname = r["file_name"] if str(r["file_name"]).lower().endswith(".pdf") else f"{r['file_name']}.pdf"
        whatsapp.send_document(phone, data, fname, f"sd-{r['id']}-{th[:10]}", caption=caption)
        ok, detail = True, "sent by the Executive Assistant bot"
    except Exception as exc:  # noqa: BLE001 - the link alone still lets them sign
        detail = f"PDF not sent: {str(exc)[:150]}"
        try:
            whatsapp.send_text(phone, caption, f"sd-{r['id']}-{th[:10]}-t")
            ok, detail = True, "link sent as text by the Executive Assistant bot; " + detail
        except Exception as exc2:  # noqa: BLE001
            detail += f"; text not sent: {str(exc2)[:150]}"
    try:
        with writes.tx() as cur:
            cur.execute(f"UPDATE {DB}.sign_desk_wa_link SET sent_ok=%s, detail=%s WHERE token_hash=%s",
                        (int(ok), detail[:500], th))
    except Exception:  # noqa: BLE001
        log.exception("sign_desk: could not record the WhatsApp result")
    return ok


def _tell(codes, text, key):
    import actions
    for c in sorted(set(c for c in codes if c)):
        actions.notify(c, text, f"{key}-{c}")


def _pamela_text(r, names, event="created"):
    """_notify_pamela's 'created' text (:732)."""
    lines = [f"*Sign Desk - new file for {names.get(r['director_code'], r['director_code'])}*", "",
             f"*{r['subject']}*  ({r['id']})", f"From: {names.get(r['sender_code'], r['sender_code'])}",
             f"Pages: {r.get('page_count') or '-'}"]
    if r.get("due_date"):
        lines.append(f"Needed by: {_fmt(r['due_date'], False)}")
    if r.get("remarks"):
        lines.append(f"Remarks: {str(r['remarks'])[:300]}")
    lines.append("Status: " + ("waiting for EA review" if r["status"] == "ea" else "sent to him for signature"))
    return "\n".join(lines)


def _decide(p, actor, phone):
    """_decide (sign_desk.py:1086) for forward / return / reject / withdraw,
    re-checked on the locked row."""
    import writes
    ref, action, remarks = _ref(p["ref"]), p["action"], (p.get("remarks") or "")[:1500]
    if action not in ("forward", "return", "reject", "withdraw"):
        raise writes.WriteError("Unknown Sign Desk action.")
    link = th = phone_to = None
    with writes.tx() as cur:
        cur.execute(f"SELECT * FROM {DB}.sign_desk_request WHERE id = %s FOR UPDATE", (ref,))
        r = cur.fetchone()
        if not r or not _can_see({actor}, r):
            raise writes.WriteError("Request not found.")
        if r["status"] not in OPEN:
            raise writes.WriteError("This request was withdrawn or already decided.")
        now = _now()
        is_ea = actor in _eas_of(r["director_code"])
        is_dir = actor in _codes_of(r["director_code"])
        if action == "forward":
            if r["status"] != "ea" or not is_ea:
                raise writes.WriteError("Only the EA can send this for signature.")
            cur.execute(f"UPDATE {DB}.sign_desk_request SET status='director', ea_code=%s, ea_remarks=%s, ea_at=%s, "
                        f"updated_at=%s WHERE id=%s AND status='ea'", (actor, remarks, now, now, ref))
            note = "sent for signature" + (f" · {remarks[:160]}" if remarks else "")
        elif action == "return":
            if r["status"] != "ea" or not is_ea:
                raise writes.WriteError("Only the EA can return this.")
            if not remarks:
                raise writes.WriteError("Remarks are required to return a file.")
            cur.execute(f"UPDATE {DB}.sign_desk_request SET status='returned', ea_code=%s, ea_remarks=%s, ea_at=%s, "
                        f"updated_at=%s WHERE id=%s AND status='ea'", (actor, remarks, now, now, ref))
            note = remarks[:200]
        elif action == "reject":
            if r["status"] != "director" or not is_dir:
                raise writes.WriteError("It isn't your turn to decide on this.")
            if not remarks:
                raise writes.WriteError("Remarks are required to reject.")
            cur.execute(f"SELECT kind FROM {DB}.sign_desk_ext WHERE req_id = %s", (ref,))
            if cur.fetchone():
                raise writes.WriteError(f"This is a workflow document: reject it in the portal ({_link(ref)}).")
            cur.execute(f"UPDATE {DB}.sign_desk_request SET status='rejected', director_remarks=%s, director_at=%s, "
                        f"updated_at=%s WHERE id=%s AND status='director'", (remarks, now, now, ref))
            note = remarks[:200]
        else:
            if actor != r["sender_code"]:
                raise writes.WriteError("Only the sender can withdraw this.")
            cur.execute(f"UPDATE {DB}.sign_desk_request SET status='withdrawn', updated_at=%s WHERE id=%s "
                        f"AND status IN ('ea','director')", (now, ref))
            note = ""
        if not cur.rowcount:
            raise writes.WriteError("Nothing changed: the request moved on meanwhile.")
        verb = {"forward": "forwarded", "return": "returned", "reject": "rejected", "withdraw": "withdrawn"}[action]
        _audit(cur, actor, verb, ref, note)
        r = dict(r, status={"forward": "director", "return": "returned", "reject": "rejected",
                            "withdraw": "withdrawn"}[action])
        if action == "forward":
            r.update(ea_code=actor, ea_remarks=remarks)
        if action == "reject":
            r.update(director_remarks=remarks)
        names = _names([r], extra=[actor])
        if action == "forward":                         # the EA approved it: WhatsApp the signer (:1150)
            phone_to = _phone_of(cur, r["director_code"])
            if phone_to:
                link, th = _new_wa_link(cur, r, r["director_code"], phone_to, actor)
                _audit(cur, actor, "wa_sent", ref,
                       f"WhatsApp with the file and a sign link to {names.get(r['director_code'], r['director_code'])}")
            else:
                _audit(cur, actor, "wa_not_sent", ref,
                       f"no WhatsApp number for {names.get(r['director_code'], r['director_code'])}")
    # after the commit: the people the portal mails (_mail :455), on WhatsApp
    who = lambda c: names.get(c, c)
    head = f"{r['subject']} ({ref})"
    if action == "forward":
        if link:
            _send_signer(r, names, phone_to, link, th)
        _tell([r["sender_code"]], f"Sign Desk: {who(actor)} reviewed your file {head} and sent it for "
                                  f"{who(r['director_code'])}'s signature.", f"sd-{ref}-fwd")
        return f"Sent for signature: {head}. {who(r['director_code'])} has the file and a view & sign link."
    if action == "return":
        _tell([r["sender_code"]], f"Sign Desk: {who(actor)} returned your file {head} before signature.\n"
                                  f"Reason: {remarks}\nSend a corrected copy as a revision: {_link(ref)}", f"sd-{ref}-ret")
        return f"Returned to {who(r['sender_code'])} with your remarks: {head}."
    if action == "reject":
        _tell([r["sender_code"], *_eas_of(r["director_code"])],
              f"Sign Desk: {who(r['director_code'])} rejected {head}.\nReason: {remarks}", f"sd-{ref}-rej")
        return f"Rejected: {head}. {who(r['sender_code'])} has been told the reason."
    return f"Withdrawn: {head}."


def _sign_link(p, actor, phone):
    """A fresh view & sign link for the signer who asked, sent to the asker's
    own WhatsApp (the number the bot identified them by). Same row and the
    same audit action the owner's link regeneration used ('wa_link_new')."""
    import writes
    ref = _ref(p["ref"])
    with writes.tx() as cur:
        cur.execute(f"SELECT * FROM {DB}.sign_desk_request WHERE id = %s FOR UPDATE", (ref,))
        r = cur.fetchone()
        if not r or r["status"] != "director" or actor not in _codes_of(r["director_code"]):
            raise writes.WriteError(f"{ref} is not waiting for your signature.")
        link, _ = _new_wa_link(cur, r, r["director_code"], re.sub(r"\D", "", phone or "")[:20], actor)
        name = (tasks.names_for([actor]) or {}).get(actor, actor)
        _audit(cur, actor, "wa_link_new", ref, f"new view & sign link for {name} (asked on WhatsApp)")
    return (f"*{r['subject']}* ({ref})\nView and sign (or reject) here:\n{link}\n\n"
            f"The link is only for you and works for {WA_LINK_HOURS} hours.")


def _photo_pdf(data):
    """One photo -> a one-page A4 PDF laid out like the portal's buildSourcePdf
    (sign_desk.html:540): A4 (landscape for a wide photo), 24 pt margin, the
    photo scaled to fit with 80 pt left free at the foot, top-aligned."""
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas
    img = ImageReader(io.BytesIO(data))
    iw, ih = img.getSize()
    a4, m = (595.28, 841.89), 24
    size = (a4[1], a4[0]) if iw > ih else a4
    w_, h_ = size
    s = min((w_ - 2 * m) / iw, (h_ - 2 * m - 80) / ih)
    w, h = iw * s, ih * s
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=size)
    c.drawImage(img, (w_ - w) / 2, h_ - m - h, w, h)
    c.showPage()
    c.save()
    return buf.getvalue()


def _page_count(pdf):
    try:
        import pypdf
        return len(pypdf.PdfReader(io.BytesIO(pdf)).pages)
    except Exception:  # noqa: BLE001 - not installed or unreadable: count like create_system_request (:247)
        return max(1, len(re.findall(rb"/Type\s*/Page(?![A-Za-z])", pdf)))


def _safe_name(s, default="document"):
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(s or "")).strip()[:116] or default   # api_create :1065
    return n if n.lower().endswith(".pdf") else n + ".pdf"


def _submit(p, actor, phone):
    """api_create (sign_desk.py:1026) + _save_upload (:933): the file to S3 at
    sign_desk/<id>.pdf, a sign_desk_file row (claimed), the request, the audit
    row, then the portal's notices."""
    import actions
    import attachments
    import whatsapp
    import writes
    m = actions._media(phone)
    if not m or m.get("at") != p.get("media_at"):
        raise writes.WriteError("The file you sent has expired or changed; send it again and ask again.")
    data, mime = whatsapp.download_media(m["msg"])
    if p["kind"] == "pdf":
        if not data.startswith(b"%PDF-"):
            raise writes.WriteError("Only PDF files can be stored.")
        pages, fname = _page_count(data), _safe_name(re.sub(r"\.pdf$", "", p.get("name") or "", flags=re.I))
    else:
        if not str(mime or "image/").startswith("image/"):
            raise writes.WriteError("That file is not a photo.")
        data, pages, fname = _photo_pdf(data), 1, _safe_name(p["subject"], "Scanned document")
    if len(data) > MAX_UPLOAD:
        raise writes.WriteError("The file is too large. The limit is 25 MB.")
    d = next((x for x in _directors() if x["code"] == p["director"]), None)
    if not d:
        raise writes.WriteError("Pick the Reporting Doer who should sign.")
    fid = secrets.token_hex(16)
    sha = hashlib.sha256(data).hexdigest()
    s3, cfg = attachments._client("intrasite")
    prefix = (cfg.get("prefix") or "").strip("/")
    s3.put_object(Bucket=cfg["bucket"], Key=(prefix + "/" if prefix else "") + f"{S3_DIR}/{fid}.pdf",
                  Body=data, ContentType="application/pdf")
    status = "ea" if _eas_of(p["director"]) else "director"
    link = th = phone_to = None
    with writes.tx() as cur:
        if not _consented(actor, cur):
            raise writes.WriteError(f"Accept the Sign Desk privacy notice in the portal first ({_link()}).")
        prev = p.get("prev")
        if prev:
            cur.execute(f"SELECT sender_code FROM {DB}.sign_desk_request WHERE id = %s", (prev,))
            pr = cur.fetchone()
            if not pr or pr.get("sender_code") != actor:
                prev = None
        now = _now()
        cur.execute(f"INSERT INTO {DB}.sign_desk_file (id, owner_code, sha256, size, used, created_at) "
                    f"VALUES (%s,%s,%s,%s,1,%s)", (fid, actor, sha, len(data), now))
        for _ in range(20):
            ref = "AS-" + now.strftime("%Y%m%d") + "-" + "".join(
                secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4))
            cur.execute(f"SELECT 1 FROM {DB}.sign_desk_request WHERE id=%s", (ref,))
            if not cur.fetchone():
                break
        else:
            raise writes.WriteError("Could not make a reference number; please try again.")
        cur.execute(f"""INSERT INTO {DB}.sign_desk_request
            (id, subject, remarks, due_date, sender_code, director_code, status, placement, fields, file_name, page_count,
             file_id, original_hash, work_id, work_hash, prev_id, created_at, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (ref, p["subject"], p["remarks"], p.get("due"), actor, p["director"], status, p["placement"],
                     json.dumps([]), fname, pages, fid, sha, fid, sha, prev, now, now))
        names = tasks.names_for(sorted({actor, p["director"], PAMELA_NOTIFY_CODE, *_eas_of(p["director"])}))
        signer_name = names.get(p["director"], p["director"])
        _audit(cur, actor, "created", ref, f"{pages} page(s), to {signer_name}" + (" via EA" if status == "ea" else "")
               + (f", revision of {prev}" if prev else ""))
        r = {"id": ref, "subject": p["subject"], "remarks": p["remarks"], "due_date": p.get("due"),
             "sender_code": actor, "director_code": p["director"], "status": status, "page_count": pages,
             "file_name": fname, "work_id": fid, "ea_code": None, "ea_remarks": None}
        if status == "director":                         # no EA: straight to the signer (:1078)
            phone_to = _phone_of(cur, p["director"])
            if phone_to:
                link, th = _new_wa_link(cur, r, p["director"], phone_to, actor)
                _audit(cur, actor, "wa_sent", ref, f"WhatsApp with the file and a sign link to {signer_name}")
            else:
                _audit(cur, actor, "wa_not_sent", ref, f"no WhatsApp number for {signer_name}")
        pamela = p["director"] in (_codes_of(PAMELA_WATCH_SIGNER) | {PAMELA_WATCH_SIGNER})
        if pamela:                                       # _notify_pamela 'created' (:720)
            _audit(cur, actor, "wa_pamela_sent", ref,
                   f"created: WhatsApp notice to {names.get(PAMELA_NOTIFY_CODE, PAMELA_NOTIFY_CODE)} (from the bot)")
    # after the commit: who the portal mails on 'sent' (EAs, else the signer), on WhatsApp
    eas = _eas_of(p["director"])
    sender = names.get(actor, actor)
    if eas:
        _tell([e for e in eas if not (pamela and e == PAMELA_NOTIFY_CODE)],
              f"Sign Desk: {sender} sent a file for {signer_name}'s signature: {p['subject']} ({ref}).\n"
              f"Please review it and send it for signature, or return it: {_link(ref)}", f"sd-{ref}-new")
    elif link:
        _send_signer(r, names, phone_to, link, th)
    if pamela:
        _tell([PAMELA_NOTIFY_CODE], _pamela_text(r, names), f"sd-{ref}-pamela")
    where = f"with {', '.join(names.get(e, e) for e in eas)} (EA) for review first" if eas else "straight to the signer"
    return f"Sent to Sign Desk: {ref} \"{p['subject']}\" for {signer_name}'s signature, {where}. {_link(ref)}"


ACTIONS = {"decide": _decide, "sign_link": _sign_link, "submit": _submit}


# ── tools ──────────────────────────────────────────────────────────────────
_REF_PROP = {"type": "string", "description": "Sign Desk reference, e.g. AS-20261209-E6LV"}

TOOLS = [
    {"name": "signdesk_list", "who": "all",
     "description": "Sign Desk documents for the asker: waiting for their signature, waiting for their review as "
                    "EA, and the ones they sent with status. box: waiting (default: all three), to_sign, to_review, "
                    "sent, signed_by_me, all_open (Sign Desk admins only).",
     "input_schema": {"type": "object", "properties": {
         "box": {"type": "string", "enum": ["waiting", "to_sign", "to_review", "sent", "signed_by_me", "all_open"]}},
         "additionalProperties": False}},
    {"name": "signdesk_get", "who": "all",
     "description": "One Sign Desk request: details, history and the portal link. send attaches the PDF: "
                    "auto (signed copy if signed, else the current one), signed, current, original, none.",
     "input_schema": {"type": "object", "properties": {
         "ref": _REF_PROP,
         "send": {"type": "string", "enum": ["none", "auto", "signed", "current", "original"]}},
         "required": ["ref"], "additionalProperties": False}},
    {"name": "prepare_signdesk_review", "who": _is_ea,
     "description": "EA / PA only: send a Sign Desk file waiting for review on for signature (action=forward, "
                    "remarks optional) or return it to the sender (action=return, remarks required). Asker confirms.",
     "input_schema": {"type": "object", "properties": {
         "ref": _REF_PROP, "action": {"type": "string", "enum": ["forward", "return"]},
         "remarks": {"type": "string"}}, "required": ["ref", "action"], "additionalProperties": False}},
    {"name": "prepare_signdesk_reject", "who": "all",
     "description": "The signer rejects a Sign Desk file waiting for their signature (remarks required). Asker confirms.",
     "input_schema": {"type": "object", "properties": {"ref": _REF_PROP, "remarks": {"type": "string"}},
                      "required": ["ref", "remarks"], "additionalProperties": False}},
    {"name": "prepare_signdesk_withdraw", "who": "all",
     "description": "The sender withdraws their own Sign Desk request that is still open. Asker confirms.",
     "input_schema": {"type": "object", "properties": {"ref": _REF_PROP},
                      "required": ["ref"], "additionalProperties": False}},
    {"name": "prepare_signdesk_sign_link", "who": "all",
     "description": "For the signer who wants to sign on the phone: a private one-tap 'view & sign' link to the "
                    "document (signing happens in the portal page it opens). Asker confirms.",
     "input_schema": {"type": "object", "properties": {"ref": _REF_PROP},
                      "required": ["ref"], "additionalProperties": False}},
    {"name": "prepare_signdesk_submit", "who": "all",
     "description": "Send the asker's last WhatsApp file (PDF or one photo) to Sign Desk for signature. signer "
                    "defaults to their own Reporting Doer; placement last (default) / every / initials; "
                    "revision_of = an earlier ref of theirs. Asker confirms.",
     "input_schema": {"type": "object", "properties": {
         "subject": {"type": "string"}, "remarks": {"type": "string"},
         "due_date": {"type": "string", "description": "YYYY-MM-DD, optional"},
         "signer": {"type": "string", "description": "Reporting Doer name or code; empty = asker's own"},
         "placement": {"type": "string", "enum": ["last", "every", "initials"]},
         "revision_of": {"type": "string"}},
         "required": ["subject"], "additionalProperties": False}},
]


# ── open requests by person (the reminder and features.my_day) ─────────────
def open_requests():
    """Every request waiting on someone: status ea or director."""
    return tasks._q(f"SELECT {_COLS} FROM {DB}.sign_desk_request WHERE status IN ('ea','director') "
                    "ORDER BY created_at", limit=400)


def waiting_for(codes, rows):
    """(to_sign, to_review) among `rows` for a person holding `codes`: to sign
    when they are the signer (any code of the Reporting Doer), to review when
    they are an EA of the signer (the portal's lists, api_requests :904)."""
    codes = {str(c).upper() for c in codes}
    sign = [r for r in rows if r.get("status") == "director" and codes & _codes_of(r.get("director_code"))]
    review = [r for r in rows if r.get("status") == "ea" and codes & set(_eas_of(r.get("director_code")))]
    return sign, review


def _ea_copy_to(r):
    """The EA who gets the copy WITH a link, as _whatsapp_signer (:603) picks
    her: the request's reviewing EA, else the first EA mapped to the signer.
    Stricter than the portal: only an EA mapped to this signer (a link signs
    as the signer), and never the signer himself."""
    group = _codes_of(r.get("director_code"))
    mapped = [e for e, ds in access.PC_DIRECTOR_EAS.items() if group & {str(x).upper() for x in ds}]
    ea = str(r.get("ea_code") or "").strip().upper()
    if ea not in mapped:
        ea = mapped[0] if mapped else ""
    return "" if (not ea or ea in group) else ea


# ── scheduled reminder: OFF unless SIGNDESK_REMINDER=1 or SIGNDESK_MORNING_LINKS=1 ──
# Mon-Sat 10:00 IST. SIGNDESK_REMINDER alone: the plain list (refs + portal
# link) to each signer and EA. SIGNDESK_MORNING_LINKS=1 (needs write access):
# a fresh private view & sign link per file to the signer, the EA's copy with
# her own links, and her review list (_morning_links below).
# ── scheduled reminder: OFF unless SIGNDESK_REMINDER=1 or SIGNDESK_MORNING_LINKS=1 ──
# Mon-Sat 10:00 IST. SIGNDESK_REMINDER alone: the plain list (refs + portal
# link) to each signer and EA. SIGNDESK_MORNING_LINKS=1 (needs write access):
# a fresh private view & sign link per file to the signer, the EA's copy with
# her own links, and her review list (_morning_links below).
def _env_on(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _links_on():
    """SIGNDESK_MORNING_LINKS=1: the 10:00 list carries a fresh view & sign
    link per file, and the EA gets her copy with her own links."""
    return _env_on("SIGNDESK_MORNING_LINKS")


def _reminder_on():
    return _env_on("SIGNDESK_REMINDER") or _links_on()


def _reminder_when(now):
    return _reminder_on() and now.weekday() < 6 and now.hour == 10 and now.minute == 0


def _reminder_run(now):
    """Morning list to each signer (status director) and EA (status ea) with
    files waiting on them."""
    if not _reminder_on():
        return
    rows = open_requests()
    names = _names(rows)
    if _links_on():
        import writes
        if writes.enabled():
            return _morning_links(now, rows, names)
        log.warning("sign desk morning links: no write access here; sending the plain list")
    todo = {}
    for r in rows:
        who = [r["director_code"]] if r["status"] == "director" else _eas_of(r["director_code"])
        for c in who:
            todo.setdefault(c, []).append(r)
    for code, items in todo.items():
        lines = [f"*Sign Desk - {len(items)} file(s) waiting for you*"]
        for r in items[:15]:
            lines.append(f"- {r['id']}: {r['subject']} (from {names.get(r['sender_code'], r['sender_code'])}, "
                         f"{'to sign' if r['status'] == 'director' else 'to review'})")
        lines.append(_link())
        _tell([code], "\n".join(lines), f"sd-remind-{now:%Y%m%d}")


MORNING_MAX = 15                          # files with a link in one message


def _first(name):
    return (" " + str(name).split()[0].title()) if str(name or "").split() else ""


def _doc_lines(k, r, names, link, signer=None):
    out = [f"{k}. *{r['subject']}*  ({r['id']})",
           f"   From: {names.get(r['sender_code'], r['sender_code'])}"
           + (f" · for {signer}" if signer else "")
           + (f" · needed by {_fmt(r['due_date'], False)}" if r.get("due_date") else "")]
    if r.get("ea_code") and r.get("ea_remarks"):
        out.append(f"   EA: {str(r['ea_remarks'])[:150]}")
    out.append(f"   View & sign: {link}")
    return out


def morning_signer_text(name, items):
    """items: [(row, link, names)]"""
    lines = [f"*Sign Desk - {len(items)} file(s) waiting for your signature*", f"Good morning{_first(name)}.", ""]
    for k, (r, link, names) in enumerate(items[:MORNING_MAX], 1):
        lines += _doc_lines(k, r, names, link)
    if len(items) > MORNING_MAX:
        lines.append(f"…and {len(items) - MORNING_MAX} more in Sign Desk: {_link()}")
    lines += ["", f"Each link is only for you and works for {WA_LINK_HOURS} hours. All files: {_link()}"]
    return "\n".join(lines)


def morning_ea_text(name, copies, reviews):
    """copies: [(row, link, names, signer_name)]; reviews: [(row, names, signer_name)]"""
    lines = [f"*Sign Desk - your morning list (EA)*", f"Good morning{_first(name)}."]
    if copies:
        lines += ["", f"*Waiting for signature ({len(copies)}), copy for you:*"]
        for k, (r, link, names, signer) in enumerate(copies[:MORNING_MAX], 1):
            lines += _doc_lines(k, r, names, link, signer)
        if len(copies) > MORNING_MAX:
            lines.append(f"…and {len(copies) - MORNING_MAX} more in Sign Desk: {_link()}")
        signers = sorted({c[3] for c in copies})
        lines.append(f"These links sign as {', '.join(signers)} and work for {WA_LINK_HOURS} hours: "
                     "do not forward them.")
    if reviews:
        lines += ["", f"*Waiting for your review ({len(reviews)}):*"]
        for r, names, signer in reviews[:MORNING_MAX]:
            lines.append(f"- {r['id']}: {r['subject']} (from {names.get(r['sender_code'], r['sender_code'])}, "
                         f"for {signer}) {_link(r['id'])}")
        if len(reviews) > MORNING_MAX:
            lines.append(f"…and {len(reviews) - MORNING_MAX} more: {_link()}")
    return "\n".join(lines)


def _morning_links(now, rows, names):
    """The 10:00 list with links (SIGNDESK_MORNING_LINKS=1). One message per
    number: to each signer, every file waiting for his signature with a fresh
    private view & sign link (a sign_desk_wa_link row on HIS number, 72 h,
    only the token's hash stored, as _whatsapp_signer :590); to each EA, the
    copy of her signer's files with HER OWN link rows (detail "EA copy to
    <code>", :612) plus the files waiting for her review. A link goes only to
    the signer's number or his EA's. Returns [(code(s), outcome)]."""
    import whatsapp
    import writes
    day = now.date()
    sign_rows = [r for r in rows if r.get("status") == "director"]
    review_rows = [r for r in rows if r.get("status") == "ea"]
    signer_name = lambda r: names.get(str(r.get("director_code") or "").upper(), r.get("director_code"))  # noqa: E731
    want = {}                         # code -> {"sign": [rows], "copy": [rows], "review": [rows]}
    for r in sign_rows:
        group = sorted(_codes_of(r["director_code"]))
        who = str(r["director_code"]).upper() if str(r["director_code"]).upper() in group else group[0]
        want.setdefault(who, {"sign": [], "copy": [], "review": []})["sign"].append(r)
        ea = _ea_copy_to(r)
        if ea:
            want.setdefault(ea, {"sign": [], "copy": [], "review": []})["copy"].append(r)
    for r in review_rows:
        for ea in _eas_of(r["director_code"]):
            want.setdefault(ea, {"sign": [], "copy": [], "review": []})["review"].append(r)
    if not want:
        return []
    with writes.tx() as cur:
        phones = {c: _phone_of(cur, c) for c in sorted(want)}
    per = {}                          # phone -> merged lists (a person may hold two codes)
    for c, w in sorted(want.items()):
        ph = phones.get(c)
        if not ph:
            log.warning("sign desk morning: no WhatsApp number for %s", c)
            continue
        slot = per.setdefault(ph, {"codes": [], "sign": {}, "copy": {}, "review": {}})
        slot["codes"].append(c)
        for k in ("sign", "copy", "review"):
            for r in w[k]:
                slot[k].setdefault(r["id"], (r, c))
    out = []
    for ph, slot in sorted(per.items()):
        for ref in list(slot["copy"]):        # his own copy already carries his link (portal: ea_phone != phone)
            if ref in slot["sign"]:
                slot["copy"].pop(ref)
        if not (slot["sign"] or slot["copy"] or slot["review"]):
            continue
        links = []                            # (token_hash) to mark sent
        sign_items, copies = [], []
        try:
            with writes.tx() as cur:
                for ref, (r, _c) in slot["sign"].items():
                    link, th = _new_wa_link(cur, r, r["director_code"], ph, None, "morning list")
                    links.append(th)
                    sign_items.append((r, link, names))
                for ref, (r, c) in slot["copy"].items():
                    link, th = _new_wa_link(cur, r, r["director_code"], ph, None, f"EA copy to {c} (morning list)")
                    links.append(th)
                    copies.append((r, link, names, signer_name(r)))
        except Exception as exc:  # noqa: BLE001 - no links for this one; the rest still go
            log.warning("sign desk morning: links not created for %s: %s", slot["codes"], exc)
            out.append((",".join(slot["codes"]), f"failed: {str(exc)[:100]}"))
            continue
        reviews = [(r, names, signer_name(r)) for r, _c in slot["review"].values()]
        me = slot["codes"][0]
        texts = []
        if sign_items:
            texts.append(morning_signer_text(names.get(me, ""), sign_items))
        if copies or reviews:
            ea_code = next((c for c in slot["codes"] if c in access.PC_DIRECTOR_EAS), me)
            texts.append(morning_ea_text(names.get(ea_code, ""), copies, reviews))
        ok, detail = True, "morning list: sent by the Executive Assistant bot"
        for i, t in enumerate(texts):
            try:
                whatsapp.send_text(ph, t, f"sd-morning-{day:%Y%m%d}-{ph[-10:]}-{i}", priority="normal")
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, f"morning list not sent: {str(exc)[:150]}"
        try:
            with writes.tx() as cur:
                for th in links:
                    cur.execute(f"UPDATE {DB}.sign_desk_wa_link SET sent_ok=%s, detail=LEFT(CONCAT(COALESCE(detail,''), "
                                f"'; ', %s), 500) WHERE token_hash=%s", (int(ok), detail[:400], th))
        except Exception:  # noqa: BLE001
            log.exception("sign desk morning: could not record the WhatsApp result")
        out.append((",".join(slot["codes"]), "sent" if ok else detail))
    return out


JOBS = [features.Job("signdesk_reminder", _reminder_when, _reminder_run)]
