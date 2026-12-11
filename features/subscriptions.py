"""
Scheduled reports (Dec 2026): "Send me the PC pending list every Monday 10 am".

Tools (every identified employee):
  sub_prepare_add(question, schedule)  parse the schedule, read it back, save on YES
  sub_list                             the asker's subscriptions
  sub_prepare_remove(id)               delete one, on YES

Kept in the local store (never the portal DB), per number:
  "subs.<last 10 digits>" = {"next_id": n, "items": [{id, q, sched, phone, emp,
                             created, fails, last_slot, active}]}
  "subs.index"            = [last-10-digit keys that have subscriptions]
  "subs.sent.<date>"      = deliveries made that day (global daily cap)
At most MAX_PER_PERSON (5) per person.

SCHEDULE (parse_schedule; IST, minutes allowed):
  daily        "daily", "every day", "roj", "protidin" ...        + time
  weekdays     "weekdays", "working days", "mon-sat"               = Monday to Saturday
               (Alcove works Saturdays; Sunday is off). For Mon-Fri say
               "every mon,tue,wed,thu,fri".
  weekly       one or more day names / ranges ("every monday", "mon and thu",
               "monday to friday")
  monthly      "monthly on 1st", "every month on 15", "on the 31st of every month"
               (a date the month does not have runs on its last day)
  time         "10 am", "10:30", "10.30 pm", "18:00", "noon"; none given -> 10:00
               (read back, so the asker sees it before YES)

JOB subscriptions_run (every minute while SUBSCRIPTIONS is on): a subscription
is due when its slot (today at HH:MM, on a matching day) is <= now and less than
CATCHUP_MIN minutes ago, and that slot was not run before (last_slot = dedupe,
claimed before running). Each due one:
  * the number is identified again (tasks.identify); not an active employee any
    more, ambiguous, or now a different employee -> all of that number's
    subscriptions are dropped;
  * the bot paused by the owner -> skipped (owners still get theirs);
  * assistant.answer runs with the saved question, told it is a scheduled,
    read-only report (its phone is an inert "sched-..." slot, so nothing can be
    staged on the person's real number), then text + PDF + files are sent the
    way bot.py sends them;
  * 3 failures in a row (error, or no answer) -> the subscription is switched off
    and the person is told.
The answers run on one background thread so a slow answer never holds up the
other scheduled jobs.

Env:
  SUBSCRIPTIONS=0             switch the job off (default ON: each person only
                              gets what they asked for, at the time they chose)
  SUBSCRIPTIONS_MAX_PER_DAY   global deliveries a day (default 200)
"""

import logging
import os
import queue
import re
import threading
import time
from calendar import monthrange
from datetime import datetime, timedelta

import features
import tasks

log = logging.getLogger("features.subscriptions")

NAME = "subscriptions"
MAX_PER_PERSON = 5
MAX_FAILS = 3
CATCHUP_MIN = 15
DEFAULT_TIME = "10:00"
KEY = "subs."
INDEX = "subs.index"
SENT = "subs.sent."
ASYNC = True                      # tests set False to deliver inline

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_DAY_WORDS = {
    0: ("monday", "mon", "somvar", "sombar", "sombaar", "somvaar"),
    1: ("tuesday", "tue", "tues", "mangalvar", "mongolbar", "mangalbar", "mangalwar"),
    2: ("wednesday", "wed", "budhvar", "budhbar", "budhwar"),
    3: ("thursday", "thu", "thur", "thurs", "guruvar", "guruwar", "brihaspativar", "brihospotibar", "bishudbar"),
    4: ("friday", "fri", "shukravar", "shukrobar", "sukrobar", "shukrawar"),
    5: ("saturday", "sat", "shanivar", "shonibar", "shaniwar"),
    6: ("sunday", "sun", "ravivar", "robibar", "raviwar", "rabibar"),
}
_WORD_DAY = {w: d for d, ws in _DAY_WORDS.items() for w in ws}
_DAY_RX = "|".join(sorted(_WORD_DAY, key=len, reverse=True))

PROMPT = """- Scheduled reports: 'send me X every Monday 10 am' / 'roj sakale 9 ta te amar pending pathao' -> \
sub_prepare_add(question=<the question to answer each time, in the asker's words, self-contained, \
e.g. 'PC pending list'>, schedule=<in English: 'daily 09:00', 'weekdays 18:30' (Mon-Sat), 'every monday \
10:00', 'every mon,thu 17:00', 'monthly on 1 at 10:00'>), read the summary back and ask YES. \
sub_list shows them; sub_prepare_remove(id) stops one (YES). At most 5 per person. When a message \
starts with '[Scheduled report ...]' it is such a run: answer it fully, read-only."""

_SCHED_DESC = ("When, in simple English: 'daily 09:00', 'weekdays 18:30' (Monday to Saturday), "
               "'every monday 10 am', 'every mon,thu 17:00', 'monday to friday 9:30', "
               "'monthly on 1st at 10:00'. IST.")

TOOLS = [
    {"name": "sub_prepare_add", "who": "all",
     "description": "Set up a scheduled report: the bot answers `question` for the asker automatically on "
                    "the schedule and sends it on WhatsApp (with PDF / files if the answer has them). "
                    "Returns the parsed schedule for read-back; saved only after the asker's YES.",
     "input_schema": {"type": "object", "properties": {
         "question": {"type": "string", "description": "The question to answer each time (self-contained)."},
         "schedule": {"type": "string", "description": _SCHED_DESC}},
         "required": ["question", "schedule"], "additionalProperties": False}},
    {"name": "sub_list", "who": "all",
     "description": "The asker's scheduled reports (id, question, schedule, next run, on/off).",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "sub_prepare_remove", "who": "all",
     "description": "Stop one of the asker's scheduled reports (id from sub_list). Saved after YES.",
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}},
                      "required": ["id"], "additionalProperties": False}},
]


# ── schedule parsing ────────────────────────────────────────────────────────
class ScheduleError(ValueError):
    pass


def _parse_time(s):
    """(HH, MM) from the text, or None. '10 am', '10:30', '10.30pm', '18:00', 'noon'."""
    if re.search(r"\bnoon\b|\bdupur\s*12\b", s):
        return 12, 0
    if re.search(r"\bmidnight\b", s):
        return 0, 0
    m = re.search(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)", s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if not 1 <= h <= 12 or mi > 59:
            raise ScheduleError("That time is not valid.")
        pm = m.group(3).startswith("p")
        return (h % 12) + (12 if pm else 0), mi
    m = re.search(r"\b(?:at\s+|@\s*)?(\d{1,2})[:.](\d{2})\b", s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if h > 23 or mi > 59:
            raise ScheduleError("That time is not valid.")
        return h, mi
    m = re.search(r"\b(?:at|@)\s*(\d{1,2})\b(?!\s*(?:st|nd|rd|th))", s)
    if m and int(m.group(1)) <= 23:
        return int(m.group(1)), 0
    return None


def _strip_time(s):
    s = re.sub(r"\b\d{1,2}(?:[:.]\d{2})?\s*(am|pm|a\.m\.|p\.m\.)", " ", s)
    s = re.sub(r"\b\d{1,2}[:.]\d{2}\b", " ", s)
    return re.sub(r"\b(?:at|@)\s*\d{1,2}\b(?!\s*(?:st|nd|rd|th))", " ", s)


def _days(s):
    """Day numbers named in s, ranges ('mon-fri', 'monday to friday') expanded."""
    out = []
    for m in re.finditer(rf"\b({_DAY_RX})\b\s*(?:-|to|till|through|thru)\s*\b({_DAY_RX})\b", s):
        a, b = _WORD_DAY[m.group(1)], _WORD_DAY[m.group(2)]
        out += list(range(a, b + 1)) if a <= b else list(range(a, 7)) + list(range(0, b + 1))
    s2 = re.sub(rf"\b({_DAY_RX})\b\s*(?:-|to|till|through|thru)\s*\b({_DAY_RX})\b", " ", s)
    out += [_WORD_DAY[w] for w in re.findall(rf"\b({_DAY_RX})s?\b", s2)]
    return sorted(set(out))


def parse_schedule(text):
    """'every Monday 10 am' -> {"kind": "weekly", "days": [0], "time": "10:00"}.
    kinds: daily | weekdays (Mon-Sat) | weekly (days) | monthly (date). Raises ScheduleError."""
    s = " " + re.sub(r"\s+", " ", str(text or "").strip().lower()) + " "
    if not s.strip():
        raise ScheduleError("Say when: e.g. 'every monday 10 am' or 'daily 9:30'.")
    t = _parse_time(s)
    hh, mm = t if t else map(int, DEFAULT_TIME.split(":"))
    rest = _strip_time(s)
    out = {"time": f"{hh:02d}:{mm:02d}"}
    if re.search(r"\b(monthly|every month|each month|month(?:ly)?\s+on|of (?:every|each) month|"
                 r"protimase|har mahine|prati mas)\b", rest):
        m = re.search(r"\b(\d{1,2})\s*(st|nd|rd|th)?\b", rest)
        if not m or not 1 <= int(m.group(1)) <= 31:
            raise ScheduleError("For a monthly report give the date, e.g. 'monthly on 1st at 10:00'.")
        out.update(kind="monthly", date=int(m.group(1)))
        return out
    if re.search(r"\b(weekdays?|working days?|work days?|business days?|mon\s*-\s*sat|"
                 r"monday\s+to\s+saturday)\b", rest):
        out["kind"] = "weekdays"
        return out
    days = _days(rest)
    if days:
        if days == list(range(7)):
            out["kind"] = "daily"
        elif days == list(range(6)):
            out["kind"] = "weekdays"
        else:
            out.update(kind="weekly", days=days)
        return out
    if re.search(r"\b(daily|every ?day|each day|everyday|roj|rooz|roz|rojdin|protidin|prottek din|"
                 r"har din|daily basis)\b", rest):
        out["kind"] = "daily"
        return out
    if re.search(r"\b(weekly|every week|each week)\b", rest):
        raise ScheduleError("Which day of the week? e.g. 'every monday 10 am'.")
    raise ScheduleError("I could not read that schedule. Use e.g. 'daily 09:00', 'weekdays 18:30', "
                        "'every monday 10 am', 'every mon,thu 17:00' or 'monthly on 1st at 10:00'.")


def describe(sched):
    t = datetime.strptime(sched["time"], "%H:%M").strftime("%I:%M %p").lstrip("0")
    k = sched["kind"]
    if k == "daily":
        return f"every day at {t}"
    if k == "weekdays":
        return f"Monday to Saturday at {t}"
    if k == "weekly":
        return "every " + ", ".join(DAYS[d] for d in sched["days"]) + f" at {t}"
    if k == "monthly":
        d = sched["date"]
        suf = "th" if 10 <= d % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(d % 10, "th")
        return f"every month on the {d}{suf} at {t}" + (" (or the month's last day)" if d > 28 else "")
    return str(sched)


def _runs_on(sched, day):
    k = sched["kind"]
    if k == "daily":
        return True
    if k == "weekdays":
        return day.weekday() != 6
    if k == "weekly":
        return day.weekday() in sched.get("days", [])
    if k == "monthly":
        return day.day == min(int(sched["date"]), monthrange(day.year, day.month)[1])
    return False


def slot_at(sched, day):
    h, m = map(int, sched["time"].split(":"))
    return datetime(day.year, day.month, day.day, h, m)


def due_slot(sched, now):
    """The slot (datetime) due at `now`, or None: today's slot passed less
    than CATCHUP_MIN minutes ago (a missed tick or a restart still runs it)."""
    if not _runs_on(sched, now.date()):
        return None
    s = slot_at(sched, now.date())
    return s if s <= now < s + timedelta(minutes=CATCHUP_MIN) else None


def next_run(sched, now):
    for i in range(0, 62):
        d = (now + timedelta(days=i)).date()
        if _runs_on(sched, d):
            s = slot_at(sched, d)
            if s > now:
                return s
    return None


# ── storage ─────────────────────────────────────────────────────────────────
def _ten(phone):
    d = re.sub(r"\D", "", str(phone or ""))
    return d[-10:] if len(d) >= 10 else d


def _load(phone):
    import store
    v = store.get(KEY + _ten(phone))
    return v if isinstance(v, dict) else {"next_id": 1, "items": []}


def _save(phone, data):
    import store
    ten = _ten(phone)
    idx = store.get(INDEX)
    idx = list(idx) if isinstance(idx, list) else []
    if data["items"]:
        store.put(KEY + ten, data)
        if ten not in idx:
            store.put(INDEX, idx + [ten])
    else:
        store.delete(KEY + ten)
        if ten in idx:
            store.put(INDEX, [x for x in idx if x != ten])


def _view(it, now):
    nxt = next_run(it["sched"], now) if it.get("active", True) else None
    return {"id": it["id"], "question": it["q"], "schedule": describe(it["sched"]),
            "on": bool(it.get("active", True)),
            "next_run": nxt.strftime("%a %d %b %Y %H:%M") if nxt else None,
            **({"switched_off_because": it["off_reason"]} if it.get("off_reason") else {})}


# ── tools ───────────────────────────────────────────────────────────────────
def _clean_q(q):
    q = re.sub(r"\s+", " ", str(q or "")).strip()
    if len(q) < 3:
        raise tasks.ScopeError("Say what the report should contain, e.g. 'my pending list'.")
    return q[:300]


def run(scope, phone, name, args, state):
    if not phone or str(phone).startswith(("sim-", "sched-")):
        if name != "sub_list":
            raise tasks.ScopeError("Scheduled reports can only be set up from WhatsApp, not inside a "
                                   "scheduled report or the test page.")
    now = tasks.now()
    if name == "sub_list":
        items = _load(phone)["items"] if phone else []
        return {"subscriptions": [_view(i, now) for i in items], "max": MAX_PER_PERSON}
    if name == "sub_prepare_add":
        q = _clean_q(args.get("question"))
        try:
            sched = parse_schedule(args.get("schedule"))
        except ScheduleError as exc:
            raise tasks.ScopeError(str(exc))
        if len(_load(phone)["items"]) >= MAX_PER_PERSON:
            raise tasks.ScopeError(f"You already have {MAX_PER_PERSON} scheduled reports; stop one first "
                                   "(sub_list, then remove).")
        when = describe(sched)
        nxt = next_run(sched, now)
        summary = (f"Scheduled report: \"{q}\", {when} (IST). First one: "
                   f"{nxt:%a %d %b %H:%M}. Reply YES to save.")
        out = features.propose(phone, NAME, "add", {"q": q, "sched": sched, "emp": scope.me["emp_code"]},
                               summary, scope.me["emp_code"])
        out["schedule_parsed"] = {"when": when, **sched}
        return out
    if name == "sub_prepare_remove":
        sid = int(args.get("id") or 0)
        it = next((i for i in _load(phone)["items"] if i["id"] == sid), None)
        if not it:
            raise tasks.ScopeError(f"You have no scheduled report #{sid}.")
        return features.propose(phone, NAME, "remove", {"id": sid},
                                f"Stop scheduled report #{sid}: \"{it['q']}\" ({describe(it['sched'])})?",
                                scope.me["emp_code"])
    raise tasks.ScopeError("Unknown tool.")


_store_lock = threading.Lock()


def _add(params, actor, phone):
    with _store_lock:
        data = _load(phone)
        if len(data["items"]) >= MAX_PER_PERSON:
            return f"Not saved: you already have {MAX_PER_PERSON} scheduled reports."
        sched = parse_schedule_dict(params["sched"])
        sid = int(data.get("next_id") or 1)
        data["items"].append({"id": sid, "q": _clean_q(params["q"]), "sched": sched, "phone": str(phone),
                              "emp": params.get("emp") or actor, "created": time.time(), "fails": 0,
                              "last_slot": None, "active": True})
        data["next_id"] = sid + 1
        _save(phone, data)
    nxt = next_run(sched, tasks.now())
    return (f"Saved scheduled report #{sid}: {describe(sched)}. The first one comes "
            f"{nxt:%a %d %b at %H:%M}. Say 'stop scheduled report {sid}' to end it.")


def parse_schedule_dict(s):
    """Re-validate a stored / proposed schedule dict."""
    if not isinstance(s, dict) or s.get("kind") not in ("daily", "weekdays", "weekly", "monthly") \
            or not re.match(r"^\d{2}:\d{2}$", str(s.get("time") or "")):
        raise ScheduleError("bad schedule")
    out = {"kind": s["kind"], "time": s["time"]}
    if s["kind"] == "weekly":
        out["days"] = sorted({int(d) for d in s.get("days") or [] if 0 <= int(d) <= 6})
        if not out["days"]:
            raise ScheduleError("bad schedule")
    if s["kind"] == "monthly":
        out["date"] = int(s["date"])
    return out


def _remove(params, actor, phone):
    with _store_lock:
        data = _load(phone)
        keep = [i for i in data["items"] if i["id"] != int(params["id"])]
        if len(keep) == len(data["items"]):
            return "Nothing to stop: that scheduled report is already gone."
        data["items"] = keep
        _save(phone, data)
    return f"Stopped scheduled report #{params['id']}."


ACTIONS = {"add": _add, "remove": _remove}


# ── the job ─────────────────────────────────────────────────────────────────
def enabled():
    return os.environ.get("SUBSCRIPTIONS", "1").strip().lower() not in ("0", "false", "no", "off")


def _cap():
    try:
        return max(1, int(os.environ.get("SUBSCRIPTIONS_MAX_PER_DAY", "200")))
    except ValueError:
        return 200


def subs_when(now):
    return enabled()


def claim_due(now):
    """[(ten, item)] due now; their slots are claimed (last_slot) first, so
    a slot never runs twice even if the run fails midway."""
    import store
    due = []
    with _store_lock:
        for ten in list(store.get(INDEX) or []):
            data = store.get(KEY + ten)
            if not isinstance(data, dict):
                continue
            changed = False
            for it in data.get("items", []):
                if not it.get("active", True):
                    continue
                s = due_slot(it["sched"], now)
                if not s:
                    continue
                slot = s.strftime("%Y-%m-%d %H:%M")
                if it.get("last_slot") == slot:
                    continue
                it["last_slot"] = slot
                changed = True
                due.append((ten, dict(it), slot))
            if changed:
                store.put(KEY + ten, data)
    return due


_q = queue.Queue()
_worker = {"t": None}


def _work():
    while True:
        job = _q.get()
        try:
            deliver(*job)
        except Exception:  # noqa: BLE001 - never kill the worker
            log.exception("scheduled report failed")
        finally:
            _q.task_done()


def subs_run(now):
    if not enabled():
        return 0
    due = claim_due(now)
    for ten, it, slot in due:
        if ASYNC:
            if not _worker["t"] or not _worker["t"].is_alive():
                _worker["t"] = threading.Thread(target=_work, name="ea-subscriptions", daemon=True)
                _worker["t"].start()
            _q.put((ten, it, slot))
        else:
            deliver(ten, it, slot)
    return len(due)


def _update(ten, sid, **fields):
    import store
    with _store_lock:
        data = store.get(KEY + ten)
        if not isinstance(data, dict):
            return None
        for it in data.get("items", []):
            if it["id"] == sid:
                it.update(fields)
                store.put(KEY + ten, data)
                return it
    return None


def _drop_all(ten, why):
    import store
    with _store_lock:
        data = store.get(KEY + ten)
        n = len((data or {}).get("items", [])) if isinstance(data, dict) else 0
        store.delete(KEY + ten)
        idx = store.get(INDEX) or []
        store.put(INDEX, [x for x in idx if x != ten])
    log.info("subscriptions of …%s dropped (%d): %s", ten[-4:], n, why)


def _count_sent(day):
    import store
    with _store_lock:
        n = int(store.get(SENT + day) or 0)
        if n >= _cap():
            return False
        store.put(SENT + day, n + 1)
        return True


def _fail(ten, it, why):
    import whatsapp
    fails = int(it.get("fails") or 0) + 1
    if fails >= MAX_FAILS:
        _update(ten, it["id"], fails=fails, active=False, off_reason=why[:120])
        try:
            whatsapp.send_text(it["phone"], f"⚠️ Your scheduled report #{it['id']} (\"{it['q']}\") failed "
                               f"{fails} times in a row, so I have switched it off. Ask me to set it up "
                               f"again, or say 'my scheduled reports' to see them.",
                               f"ea-sub-off-{ten}-{it['id']}")
        except Exception as exc:  # noqa: BLE001
            log.warning("could not tell …%s about the switched-off report: %s", ten[-4:], exc)
    else:
        _update(ten, it["id"], fails=fails)
    log.warning("scheduled report …%s #%s failed (%d): %s", ten[-4:], it["id"], fails, why[:200])


def deliver(ten, it, slot):
    """Answer one subscription and send it as bot.py does. Returns an outcome word."""
    import assistant
    import config
    import mcp_client
    import store
    import whatsapp
    phone = it["phone"]
    try:
        person = tasks.identify(phone)
    except mcp_client.NotConnected:
        return "skipped: data not connected"          # an outage is not the person's failure
    except Exception as exc:  # noqa: BLE001
        _fail(ten, it, f"identify: {exc}")
        return "failed"
    if not person or person.get("ambiguous"):
        _drop_all(ten, "not an active employee any more")
        return "dropped"
    codes = {person["emp_code"]} | set(person.get("aliases") or [])
    if it.get("emp") and it["emp"] not in codes:
        _drop_all(ten, "number now belongs to another employee")
        return "dropped"
    if store.paused_until() and not (codes & config.OWNER_CODES):
        return "skipped: bot paused"
    if not _count_sent(slot[:10]):
        log.warning("scheduled reports: daily cap %d reached", _cap())
        return "skipped: daily cap"
    scope = tasks.scope_for(person, phone)
    when = describe(it["sched"])
    text = (f"[Scheduled report #{it['id']} the asker set up ({when}); this run is automatic. Answer it "
            f"fully now; do not stay silent; read-only: do not propose or stage any change and do not ask "
            f"for YES. Start the reply with a short line saying it is their scheduled report.]\n\n{it['q']}")
    inert = "sched-" + phone
    try:
        ans = assistant.answer(scope, text, [], phone=inert, lang_pref=store.get("lang:" + phone))
    except mcp_client.NotConnected:
        return "skipped: data not connected"
    except Exception as exc:  # noqa: BLE001
        _fail(ten, it, f"answer: {exc}")
        return "failed"
    finally:
        try:
            store.delete("pending." + inert)          # nothing staged in a scheduled run survives
        except Exception:  # noqa: BLE001
            pass
    if ans.silent or not (ans.text or "").strip():
        _fail(ten, it, "no answer: " + (ans.reason or "silent"))
        return "failed"
    key = f"{ten}-{it['id']}-{slot.replace(' ', '').replace(':', '').replace('-', '')}"
    head = f"🗓️ _Scheduled report #{it['id']} ({when})_\n\n"
    try:
        whatsapp.send_text(phone, head + ans.text, f"ea-sub-{key}")
    except Exception as exc:  # noqa: BLE001
        _fail(ten, it, f"send: {exc}")
        return "failed"
    if ans.pdf:
        data, fname = ans.pdf
        try:
            whatsapp.send_document(phone, data, fname, f"ea-sub-pdf-{key}")
        except Exception as exc:  # noqa: BLE001 - the text already went
            log.warning("scheduled report PDF failed: %s", exc)
    for i, (data, fname, mime) in enumerate(ans.files or []):
        try:
            whatsapp.send_document(phone, data, fname, f"ea-sub-file{i}-{key}", mime=mime)
        except Exception as exc:  # noqa: BLE001
            log.warning("scheduled report attachment failed: %s", exc)
    _update(ten, it["id"], fails=0, last_sent=time.time())
    try:                                              # so "and tomorrow?" follows on
        store.add_history(phone, "user", f"(scheduled report) {it['q']}")
        store.add_history(phone, "assistant", ans.text)
    except Exception:  # noqa: BLE001
        pass
    return "sent"


JOBS = [features.Job("subscriptions_run", subs_when, subs_run,
                     key=lambda now: now.strftime("%Y-%m-%d %H:%M"))]
