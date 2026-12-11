"""
Forward: "Sent this to Yashaswi Shroff through this bot".

fwd_prepare stages a WhatsApp to ONE named active employee, sent from the
bot's number after the asker's YES, headed "From <asker> via Alcove
Assistant". What it sends:
  last_answer  the bot's last answer to this asker, taken from the bot's own
               conversation history (store.get_history), never from text the
               model makes up, so a forward cannot pass off invented text as
               the bot's answer;
  note         a short note the asker dictates (up to 1000 characters);
  both         the note, then the last answer.
  include_pdf  the PDF the bot last sent this asker, IF bot.py keeps it (it
               does not today: see the report / _last_pdf below).
Limits: FWD_DAILY_MAX forwards a day per asker (default 10); recipients must
be active employees; not to oneself. The recipient's number is the portal's
notification number (APP.py:11712 wa_col: Mobile_Official, else Whatsapp,
else Contact_number) and is never shown to the asker.
"""

import os
import re
import time

import features
import tasks

NAME = "forward"
NOTE_MAX = 1000
BODY_MAX = 3500
PDF_MAX_AGE_S = 2 * 3600

PROMPT = ("- Forward ('send this to X', 'eta X ke pathao', 'ye X ko bhej do'): fwd_prepare(to_person, what) sends "
          "your last answer (what='last_answer'), a short note they dictate ('note'), or both, to ONE active "
          "colleague from the bot's number, headed with the asker's name; include_pdf=true to add the PDF you "
          "last sent them. Read the summary back and ask YES. At most 10 forwards a day.")

TOOLS = [
    {"name": "fwd_prepare",
     "description": "Stage forwarding to one named active employee: the bot's last answer to the asker, a "
                    "short note, or both (and optionally the last PDF sent to the asker). Header: 'From "
                    "<asker> via Alcove Assistant'. The asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "to_person": {"type": "string", "description": "Name or employee code of the recipient."},
         "what": {"type": "string", "enum": ["last_answer", "note", "both"]},
         "note": {"type": "string", "description": "The asker's own short message (for note / both)."},
         "include_pdf": {"type": "boolean"}},
         "required": ["to_person", "what"], "additionalProperties": False}},
]


def _daily_max():
    try:
        return max(1, int(os.environ.get("FWD_DAILY_MAX", "10")))
    except ValueError:
        return 10


def _count_key(code):
    return "fwd.count." + code


def _used_today(code):
    import store
    c = store.get(_count_key(code)) or {}
    return int(c.get("n") or 0) if c.get("date") == tasks.now().date().isoformat() else 0


def _last_answer(phone):
    """The bot's last answer to this number (its own history, last 2 h)."""
    import config
    import store
    hist = store.get_history(phone, config.HISTORY_TURNS, config.HISTORY_MAX_AGE_MIN)
    return next((h["content"] for h in reversed(hist) if h["role"] == "assistant"), "")


def _last_pdf(phone):
    """{'path', 'name'} of the PDF last sent to this number, or None.
    NEEDS a shared change: bot.py should, after sending ans.pdf, write the
    bytes to <DB dir>/last_pdf/<phone>.pdf and store.put('last_pdf.<phone>',
    {'path', 'name', 'at'}). Until then this always returns None."""
    import config
    import store
    p = store.get("last_pdf." + phone)
    if not p or time.time() - float(p.get("at") or 0) > PDF_MAX_AGE_S:
        return None
    base = config.DB_PATH.parent.resolve()          # where bot._keep_last_pdf writes
    try:
        path = (base / str(p.get("path") or "")).resolve()
    except (OSError, ValueError):
        return None
    if base not in path.parents or not path.is_file():
        return None
    return {"path": str(path.relative_to(base)), "name": re.sub(r"[^A-Za-z0-9_.-]", "_", p.get("name") or "report.pdf")}


def _dest(code):
    """(name, number) of an active employee, as the portal's wa_col picks it."""
    import actions
    rows = tasks._q("SELECT Person_Accountable AS name, COALESCE(NULLIF(TRIM(Mobile_Official),''), "
                    "NULLIF(TRIM(Whatsapp),''), Contact_number) AS wa FROM alcovedb_2024.Employee_Master "
                    f"WHERE Emp_Code = '{tasks._code(code)}' AND UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE'",
                    limit=1)
    if not rows:
        return None, ""
    return (rows[0].get("name") or "").strip(), actions._wa_digits(rows[0].get("wa"))


def prepare(scope, phone, to_person, what, note="", include_pdf=False):
    import actions
    me = scope.me
    if _used_today(me["emp_code"]) >= _daily_max():
        raise tasks.ScopeError(f"You have used today's {_daily_max()} forwards; try again tomorrow.")
    emp = actions.find_one(to_person)             # any active employee; ambiguity -> candidates
    if emp["code"] in {me["emp_code"], *me.get("aliases", [])}:
        raise tasks.ScopeError("That is you: forward to someone else.")
    name, wa = _dest(emp["code"])
    if not wa:
        raise tasks.ScopeError(f"{emp.get('name') or emp['code']} has no WhatsApp number on record.")
    what = (what or "last_answer").strip().lower()
    if what not in ("note", "both", "last_answer"):
        raise tasks.ScopeError("what must be last_answer, note or both.")
    note = re.sub(r"\s+\n", "\n", (note or "").strip())[:NOTE_MAX]
    parts = []
    if what in ("note", "both"):
        if not note:
            raise tasks.ScopeError("What should the note say?")
        parts.append(note)
    if what in ("last_answer", "both"):
        last = (_last_answer(phone) or "").strip()
        if not last:
            raise tasks.ScopeError("There is no recent answer of mine to forward (the last 2 hours).")
        parts.append(last)
    pdf = _last_pdf(phone) if include_pdf else None
    header = f"📨 From {me['name']} ({me['emp_code']}) via Alcove Assistant:"
    body = "\n\n".join(parts)
    if len(body) > BODY_MAX:
        body = body[:BODY_MAX].rstrip() + "…"
    text = header + "\n\n" + body
    params = {"to": emp["code"], "text": text, "pdf": pdf}
    preview = body if len(body) <= 400 else body[:400].rstrip() + "…"
    lines = [f"Send to *{name or emp.get('name')}* ({emp['code']}) on WhatsApp:", f"• Header: {header}",
             f"• Message: {preview}"]
    if pdf:
        lines.append(f"• PDF: {pdf['name']}")
    elif include_pdf:
        lines.append("• (No PDF: I don't keep the last PDF; only the text goes.)")
    lines.append(f"• Forwards left today after this: {_daily_max() - _used_today(me['emp_code']) - 1}")
    return features.propose(phone, NAME, "send", params, "\n".join(lines), me["emp_code"])


def run(scope, phone, name, args, state):
    if name == "fwd_prepare":
        return prepare(scope, phone, args.get("to_person"), args.get("what"), args.get("note") or "",
                       bool(args.get("include_pdf")))
    raise tasks.ScopeError("Unknown tool.")


def _send(params, actor, phone):
    import config
    import store
    import whatsapp
    if _used_today(actor) >= _daily_max():
        return f"Not sent: you have used today's {_daily_max()} forwards."
    name, wa = _dest(params.get("to") or "")
    if not wa:
        return "Not sent: the recipient is no longer an active employee with a WhatsApp number."
    key = f"ea-fwd-{actor}-{int(time.time())}"
    whatsapp.send_text(wa, params["text"], key)
    note = ""
    pdf = params.get("pdf")
    if pdf:
        path = (config.DB_PATH.parent / pdf["path"]).resolve()
        if (config.DB_PATH.parent).resolve() in path.parents and path.is_file():
            try:
                whatsapp.send_document(wa, path.read_bytes(), pdf["name"], key + "-pdf")
            except Exception as exc:  # noqa: BLE001 - the text already went
                note = f" (the PDF could not be sent: {str(exc)[:80]})"
        else:
            note = " (the PDF was no longer available)"
    store.put(_count_key(actor), {"date": tasks.now().date().isoformat(), "n": _used_today(actor) + 1})
    return f"Sent to {name}.{note}"


ACTIONS = {"send": _send}
JOBS = []
