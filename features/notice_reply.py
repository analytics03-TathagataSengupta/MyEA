"""
Replies to the portals' WhatsApp notices (owner, 19-Dec-2026).

Since 18-Dec-2026 every portal's WhatsApp notice (FMS step, delegation,
support ticket, checklist, Sign Desk, Process Change) goes out from the bot's
own number, so people answer them here: "done", "ho gaya", "2 din aur
chahiye". bot.py puts the quoted notice in front of the text as
(Replying to: "<notice>"), cut to 300 characters. notice_reply_lookup reads the
reference out of that notice IN CODE (not left to the model), finds the task
(tracker.task_status, read-only) and says which prepare_* tool fits the reply.
Nothing is written here: the prepare_* tool still asks the asker for YES.

The notice texts it knows (New Intrasite V2):
  Delegation   APP.py notify_delegation_created: "Task ID: DEL-20261218-0042";
               pamela.py overdue chaser: "1. Task ID: DEL-..." (several)
  Ticket       APP.py notify_st_* texts: "ST No: 6724", "Ticket #6724",
               "ST-6724" (template body)
  FMS step     mailsystem.py _render: "[New Task] <FMS> — #142 <task> (P3)",
               "FMS: <name>" / "Task: #142 — <task>", "task #142"; a label
               id like ESTI-581
  Sign Desk    sign_desk.py captions: "*<subject>*  (AS-20261209-E6LV)"
  Checklist    the bot's morning list (features/daily_checklist.py): "Your
               checklist for today ... Reply DONE ALL or the numbers"
  Process Change  features/pc_status.py: "Process Change #1065"
  MOM          "MOM 52"
"""

import re

import tasks

NAME = "notice_reply"

PROMPT = """- A message that starts with (Replying to: "...") answers one of our WhatsApp notices: call \
notice_reply_lookup FIRST with quoted = the text inside (Replying to: "...") and reply = the rest. It \
returns the task the notice is about, what the reply means (done / more_time / sign / reject / ask / ack) \
and next_tool + next_args. ack → stay_silent. Otherwise follow next_tool (ask the asker for any value \
shown as <ask: ...>, e.g. the new date), read the summary back and get YES as usual. Never mark anything \
done only because they replied; if refs is empty, ask which task they mean."""

# ── references in a notice ──────────────────────────────────────────────────
_DEL = re.compile(r"\bDEL-\d{8}-\d{3,6}\b", re.I)
_SIGN = re.compile(r"\bAS-\d{8}-[A-Z0-9]{4}\b", re.I)
_TICKET = (re.compile(r"\bST\s*No\.?\s*:?\s*#?\s*(\d{1,8})\b", re.I),
           re.compile(r"\bTicket\s*#\s*(\d{1,8})\b", re.I),
           re.compile(r"\bST-(\d{1,8})\b", re.I))
_PC = re.compile(r"\bProcess\s+Change\s*(?:request\s*)?#\s*(\d{1,7})\b|\[PC-(\d{1,7})\]", re.I)
_MOM = re.compile(r"\bMOM\s*[-#]?\s*(\d{1,7})\b", re.I)
_FMS_HEAD = re.compile(r"\[(?:New Task|Completed|Update)\]\s*(.+?)\s+[—–-]+\s+#\s*(\d{1,8})\b", re.I)
_FMS_LINE = re.compile(r"^\s*\*?FMS\*?\s*:\s*(.+?)\s*$", re.I | re.M)
_TASK_LINE = re.compile(r"^\s*\*?Task\*?\s*(?:ID|No\.?)?\s*:\s*#?\s*(\d{1,8})\b", re.I | re.M)
_TASK_HASH = re.compile(r"\btask\s*(?:id|no\.?)?\s*[:#]\s*#?\s*(\d{1,8})\b", re.I)
_LABEL = re.compile(r"\b([A-Z][A-Z0-9]{1,7})-(\d{1,7})\b")
_NOT_LABELS = {"DEL", "ST", "AS", "PC", "MOM", "AR", "P", "COVID"}
_CHECKLIST = re.compile(r"DONE\s+ALL|checklist|চেকলিস্ট|चेकलिस्ट", re.I)


def _uniq(xs):
    out = []
    for x in xs:
        if x and x not in out:
            out.append(x)
    return out


def parse(quoted):
    """{kind, refs, fms} from the notice text; kind None when nothing is found."""
    q = str(quoted or "")
    found = _uniq([m.group(0).upper() for m in _SIGN.finditer(q)])
    if found:
        return {"kind": "sign_desk", "refs": found}
    found = _uniq([m.group(0).upper() for m in _DEL.finditer(q)])
    if found:
        return {"kind": "delegation", "refs": found}
    for rx in _TICKET:
        found = _uniq([m.group(1) for m in rx.finditer(q)])
        if found:
            return {"kind": "ticket", "refs": [f"ST-{n}" for n in found]}
    found = _uniq([m.group(1) or m.group(2) for m in _PC.finditer(q)])
    if found:
        return {"kind": "process_change", "refs": found}
    m = _FMS_HEAD.search(q)
    if m:
        return {"kind": "fms", "refs": [m.group(2)], "fms": m.group(1).strip(" *")}
    fl = _FMS_LINE.search(q)
    tl = _TASK_LINE.search(q) or _TASK_HASH.search(q)
    if tl:
        return {"kind": "fms", "refs": [tl.group(1)], "fms": fl.group(1).strip(" *") if fl else ""}
    found = _uniq([f"MOM {m.group(1)}" for m in _MOM.finditer(q)])
    if found:
        return {"kind": "mom", "refs": found}
    found = _uniq([f"{a.upper()}-{b}" for a, b in _LABEL.findall(q) if a.upper() not in _NOT_LABELS])
    if found:
        return {"kind": "fms", "refs": found, "fms": fl.group(1).strip(" *") if fl else ""}
    if _CHECKLIST.search(q):
        return {"kind": "checklist", "refs": []}
    return {"kind": None, "refs": []}


# ── what the reply means ────────────────────────────────────────────────────
_ACK = re.compile(r"^\s*(ok(ay)?|k|kk|noted|seen|thik\s*(ache|achhe|hai|h)|theek\s*hai|ji|ha+n?|haa|yes\s*sir|"
                  r"sure|thanks?|thank\s*you|thnx|tnx|👍|🙏|👌|✅|ঠিক আছে|ঠিক আছে|ঠিক হ্যায়|ठीक है|जी)[\s.!🙏👍]*$", re.I)
_MORE = re.compile(r"more\s+time|extend|extension|revis|postpone|shift|resched|delay|time\s*(chahiye|lagbe|lagega|do|dao)|"
                   r"samay\s*chahiye|somoy\s*(lagbe|dao|chai)|aur\s*time|ar\s*ektu|kal\s*tak|kal\s*kar|porshu|parso|"
                   r"tomorrow|next\s+week|\d+\s*(din|days?|dino)\b|সময় লাগবে|সময় দিন|आगे बढ़ा|समय चाहिए|कल तक", re.I)
_DONE = re.compile(r"\b(done|completed?|finished|closed?|submitted|ho\s*g[a]?ya|hogaya|ho\s*gyi|ho\s*gayi|kar\s*(diya|di|dia)|"
                   r"hoye\s*(geche|gechhe|gelo|gache)|kore\s*(diyechi|dilam|felechi|diechi)|ses+h|shesh|complete\s*kar)\b|"
                   r"হয়ে গেছে|হয়ে গেছে|করে দিয়েছি|শেষ|हो गया|कर दिया|पूरा", re.I)
_REJECT = re.compile(r"\b(reject|rejected|cancel|return|nahi\s*karna|don'?t\s*sign)\b", re.I)
_NOT = re.compile(r"\b(not|nahi|nahin|nai|hoyni|hoini|hoy\s*ni|abhi\s*nahi|ekhono\s*na)\b|হয়নি|হয়নি|नहीं", re.I)
_SIGN_IT = re.compile(r"\b(sign|signed|approve|approved|link)\b", re.I)


def intent(reply):
    t = str(reply or "").strip()
    if not t:
        return "ask"
    if _ACK.match(t):
        return "ack"
    if _MORE.search(t):
        return "more_time"
    if _REJECT.search(t):
        return "reject"
    if _DONE.search(t):
        return "ask" if _NOT.search(t) else "done"
    if _SIGN_IT.search(t):
        return "sign"
    return "ask"


# ── next step ───────────────────────────────────────────────────────────────
def _next(kind, ref, what, task):
    """(next_tool, next_args, note)"""
    if what == "ack":
        return "stay_silent", {}, "A bare acknowledgement of a notice: no reply."
    if kind == "delegation":
        if what == "done":
            return "prepare_delegation_update", {"task_id": ref, "action": "Complete",
                                                 "remarks": "<ask: optional remark>"}, ""
        if what == "more_time":
            return "prepare_delegation_update", {"task_id": ref, "action": "Revision",
                                                 "new_date": "<ask: YYYY-MM-DD>", "remarks": "<ask: reason>"}, ""
        return "task_status", {"ref": ref, "kind": "delegation"}, ""
    if kind == "ticket":
        if what == "done":
            return "prepare_ticket_update", {"ticket_id": ref, "action": "Complete"}, ""
        if what == "more_time":
            return "prepare_ticket_update", {"ticket_id": ref, "action": "Extend",
                                             "new_date": "<ask: YYYY-MM-DD HH:MM>", "remarks": "<ask: reason>"}, \
                "Only the solver may extend a ticket."
        if what == "reject":
            return "prepare_cancel", {}, "Cancelling a ticket is for the full-access team only."
        return "task_status", {"ref": ref, "kind": "ticket"}, ""
    if kind == "fms":
        db = (task or {}).get("db")
        tid = str((task or {}).get("task_id") or re.sub(r"\D", "", ref) or ref)
        if what == "done":
            if db:
                return "fms_step_form", {"db": db, "task_id": tid}, \
                    "Then prepare_fms_submit with the same db / task_id and what the form needs."
            return "task_status", {"ref": ref, "kind": "fms"}, "Find the task first (add the FMS name)."
        if what == "more_time":
            return "reply", {}, ("An FMS step's planned time (TAT) is not extended from WhatsApp: the asker "
                                 "tells the FMS PC / their reporting doer, or submits the step when done.")
        return "task_status", {"ref": ref, "kind": "fms"}, ""
    if kind == "sign_desk":
        if what == "reject":
            return "prepare_signdesk_reject", {"ref": ref, "remarks": "<ask: why>"}, ""
        if what in ("sign", "done"):
            return "prepare_signdesk_sign_link", {"ref": ref}, \
                "Signing happens on the portal page the link opens; the bot cannot sign for them."
        return "signdesk_get", {"ref": ref, "send": "none"}, ""
    if kind == "process_change":
        return "process_change_track", {"task_id": int(ref)}, ""
    if kind == "mom":
        num = re.sub(r"\D", "", ref)
        if what == "done":
            return "prepare_mom_update", {"task_ids": [num], "action": "done"}, ""
        if what == "more_time":
            return "prepare_mom_update", {"task_ids": [num], "action": "revise", "new_date": "<ask: YYYY-MM-DD>"}, ""
        return "task_status", {"ref": ref, "kind": "mom"}, ""
    if kind == "checklist":
        if what == "done":
            return "daily_checklist_nudge_done", {"all": "<true for DONE ALL, else numbers: [..]>"}, \
                "The reply to the morning checklist list."
        if what == "more_time":
            return "reply", {}, "Checklist items are not extended; they are done or stay pending for the day."
        return "get_tasks", {"source": "checklist"}, ""
    return "reply", {}, "No task reference in the notice: ask which task they mean."


def _status(scope, kind, ref, fms):
    if kind not in ("delegation", "ticket", "fms", "mom"):
        return None
    import tracker
    try:
        return tracker.task_status(scope, ref, "" if kind == "fms" else kind, fms or "")
    except tasks.ScopeError as exc:
        return {"found": 0, "note": str(exc)}
    except Exception as exc:  # noqa: BLE001 - the lookup is a help, not a must
        return {"found": 0, "note": f"Lookup failed: {str(exc)[:120]}"}


def lookup(scope, args):
    quoted = str(args.get("quoted") or "")[:2000]
    reply = str(args.get("reply") or "")[:500]
    p = parse(quoted)
    what = intent(reply)
    out = {"notice_kind": p["kind"] or "unknown", "refs": p["refs"], "reply_means": what}
    if p.get("fms"):
        out["fms"] = p["fms"]
    ref = p["refs"][0] if p["refs"] else ""
    task = None
    if ref and what != "ack":
        st = _status(scope, p["kind"], ref, p.get("fms"))
        if st is not None:
            out["task_status"] = st
            ts = st.get("tasks") or []
            task = ts[0] if len(ts) == 1 else None
            if len(ts) > 1:
                out["note_many"] = "Several tasks match: ask which one (show FMS and step)."
    tool, nargs, note = _next(p["kind"], ref, what, task)
    out["next_tool"], out["next_args"] = tool, nargs
    if len(p["refs"]) > 1 and what != "ack":
        out["note_refs"] = "The notice lists several tasks: ask which one(s) they mean unless the reply says."
    if note:
        out["note"] = note
    out["rule"] = "Nothing is changed until the asker replies YES to the prepared summary."
    return out


def run(scope, phone, name, args, state):
    if name == "notice_reply_lookup":
        return lookup(scope, args)
    raise tasks.ScopeError("Unknown tool.")


TOOLS = [
    {"name": "notice_reply_lookup", "who": "all",
     "description": "For a message that replies to one of our WhatsApp notices (it starts with (Replying to: "
                    "\"...\")): reads the task reference out of the quoted notice (FMS task #, FMS name, "
                    "delegation DEL-..., ticket ST-..., Sign Desk AS-..., Process Change #, MOM, the morning "
                    "checklist list), finds the task and says which tool fits the reply (done → submit / "
                    "complete, more time → revise / extend, ok → stay silent).",
     "input_schema": {"type": "object", "properties": {
         "quoted": {"type": "string", "description": "The text inside (Replying to: \"...\")."},
         "reply": {"type": "string", "description": "What the asker wrote after it."}},
         "required": ["quoted"], "additionalProperties": False}},
]
ACTIONS = {}
JOBS = []
