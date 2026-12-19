"""
"My Day": one morning WhatsApp per person with everything pending for them
today, numbered, so a short reply ("done 1 3", "need more time on 2") maps
to the items and goes through the normal YES-confirmed actions.

What it lists (read-only; every source through an existing fetcher):
  * checklist items due today, not done       tasks._checklist (today)
  * delegations due today or overdue, open    tasks._delegation (open_carry)
  * support tickets they solve, due / overdue tasks._tickets (open_carry)
  * FMS steps due today or overdue            features.pc_desk._fetch_fms
                                              (the Master Pending list, one
                                              pass for everyone)
  * Sign Desk files waiting for them          features.sign_desk.open_requests
    (to sign / to review as EA)               + waiting_for
Sorted: overdue first, then by due time; Sign Desk last. Short lines,
"1. 11:00 Task name (FMS X)", at most LIST_MAX numbered lines.

The numbered list is kept per number (store "myday.<last 10 digits>": the
day and each number's kind / id / FMS schema), and my_day_reply maps the
numbers to the existing prepare_* actions: checklist done
(actions.prepare_checklist_done, several at once), delegation complete /
revise, ticket close / extend, FMS step submit (actions.prepare_fms_submit),
MOM done / revise. Only ONE change can wait for a YES at a time
(actions.propose), so a reply covering several kinds stages the first group
and returns the rest for the model to do after the YES. Nothing is written
without the asker's YES.

Checklist nudge (features.daily_checklist, 09:30) and My Day (09:15) on
together: My Day replaces the nudge for the people it reaches.
  * My Day writes the nudge's own store key ("nudge.checklist.<number>") with
    today's checklist ids when it sends, so nudge_run skips that number and a
    bare "DONE ALL" still marks today's checklist; numbers given to
    daily_checklist_nudge_done are passed on here (My Day's numbering).
  * daily_checklist.nudge_when holds the nudge while My Day is on and has not
    run yet today (holds_nudge), so a late start (bot up at 09:40) still sends
    My Day first. Switching the my_day job off on WhatsApp releases it.
  * If the nudge did go first anyway, My Day leaves the checklist items out
    for that number ("your checklist came separately").
People My Day does not reach (MY_DAY_CODES pilot, audience) still get the
plain nudge.

Env:
  MY_DAY=1                 turn the job on (default off)
  MY_DAY_CODES=AR..,..     pilot allow-list of employee codes (optional)
  MY_DAY_AUDIENCE          'users' (default: people who messaged the bot in
                           the last 30 days) or 'all' (everyone with
                           something pending today)
  MY_DAY_MAX               at most this many messages a day (default 300)
"""

import logging
import os
import time
from datetime import datetime

import features
import tasks

log = logging.getLogger("features.my_day")

NAME = "my_day"
KEY = "myday."
JOB_NAME = "my_day"
LIST_MAX = 25
CHUNK = 40                         # codes per checklist / delegation / ticket query
WINDOW = ((9, 15), (10, 15))       # Mon-Sat, IST

PROMPT = """- My Day morning message: Mon-Sat the bot may send one numbered list of everything pending today \
(checklist, delegations, tickets, FMS steps, Sign Desk) ending with 'reply done 1 3 or need more time on 2'. \
A short reply like 'done 1 3', '2 done', 'need more time on 2 till 22 Dec', 'extend 4 to Monday' with no \
other context is the answer to it: call my_day_reply (numbers, action done / more_time, new_date and a \
reason for more time), then read the summary back and ask YES. If it returns still_to_do, after the YES (or \
NO) call my_day_reply again with those numbers. A bare 'DONE ALL' stays daily_checklist_nudge_done."""

TOOLS = [
    {"name": "my_day_reply",
     "description": "Answer to the bot's numbered 'My Day' morning message: maps the item numbers to today's "
                    "items and stages the normal change for them (the asker then replies YES): checklist done, "
                    "delegation complete / revise, ticket close / extend, FMS step submit, MOM done / revise. "
                    "Only one change waits for YES at a time: the rest comes back in still_to_do. Sign Desk "
                    "items return their reference (sign in the portal or with a view & sign link).",
     "input_schema": {"type": "object", "properties": {
         "numbers": {"type": "array", "items": {"type": "integer"},
                     "description": "Item numbers from the My Day message (1 = first)."},
         "action": {"type": "string", "enum": ["done", "more_time"],
                    "description": "done (default), or more_time for a new date."},
         "new_date": {"type": "string", "description": "For more_time: YYYY-MM-DD (tickets: YYYY-MM-DD HH:MM)."},
         "remarks": {"type": "string", "description": "Reason / remark (needed for more_time)."},
         "decision": {"type": "string", "description": "FMS step decision label, if the step has choices."},
         "values": {"type": "object", "description": "FMS step form fields, if any."}},
         "required": ["numbers"], "additionalProperties": False}},
]

LABEL = {"checklist": "Checklist", "delegation": "Delegation", "ticket": "Ticket", "fms": "FMS",
         "sign": "Sign Desk: to sign", "review": "Sign Desk: to review"}


# ── settings ────────────────────────────────────────────────────────────────
def _flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def on():
    return _flag("MY_DAY")


def _allow_list():
    raw = os.environ.get("MY_DAY_CODES", "")
    return {c.strip().upper() for c in raw.split(",") if tasks._CODE_RE.match(c.strip().upper())}


def _max_sends():
    try:
        return max(1, int(os.environ.get("MY_DAY_MAX", "300")))
    except ValueError:
        return 300


def _in_window(now):
    return now.weekday() != 6 and WINDOW[0] <= (now.hour, now.minute) < WINDOW[1]


def when(now):
    """Mon-Sat, 09:15 to 10:14 IST (once a day: scheduler key)."""
    return on() and _in_window(now)


def holds_nudge(now):
    """True while the 09:30 checklist nudge must wait for My Day: My Day is on,
    not switched off on WhatsApp, its window is still open and it has not run
    today (the scheduler stores the day under 'job.my_day' before running)."""
    import store
    if not on() or not _in_window(now):
        return False
    off = store.jobs_off()
    if "*" in off or JOB_NAME in off:
        return False
    return store.get(f"job.{JOB_NAME}") != now.strftime("%Y-%m-%d")


# ── gathering ───────────────────────────────────────────────────────────────
def _chunks(codes, n=CHUNK):
    codes = sorted(c for c in codes if tasks._CODE_RE.match(c))
    return [codes[i:i + n] for i in range(0, len(codes), n)]


def _item(kind, emp, id_, task, due, label=None, db=None):
    return {"kind": kind, "emp": emp, "id": str(id_), "db": db, "task": str(task or "").strip()[:80] or "(no name)",
            "due": due, "label": label or LABEL[kind]}


def _task_items(codes, day, errors):
    out = []
    for part in _chunks(codes):
        for label, fn in (("checklist", lambda c: tasks._checklist(c, day, day)),
                          ("delegation", lambda c: tasks._delegation(c, day, day, True)),
                          ("ticket", lambda c: tasks._tickets(c, day, day, True))):
            try:
                rows = tasks.fetch_split(fn, part)
            except tasks.mcp_client.NotConnected:
                raise
            except Exception as exc:  # noqa: BLE001 - one source down must not hide the rest
                errors.append(f"{label}: {str(exc)[:100]}")
                continue
            for t in rows:
                if t["done"] or t.get("shifted"):
                    continue
                lab = f"Ticket ST-{t['id']}" if label == "ticket" else None
                out.append(_item(label, t["emp"], t["id"], t["task"], t["planned"], lab))
    return out


def _fms_items(codes, day, errors):
    from features import pc_desk
    end = datetime.combine(day, datetime.max.time())
    wanted = set(codes)
    try:
        rows, failed = pc_desk._fetch_fms()
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001
        errors.append(f"FMS: {str(exc)[:100]}")
        return []
    errors += failed
    out = []
    for r in rows:
        due = tasks._d(r.get("planned_end_time"))
        if not due or due > end or due.date() < pc_desk.PC_MIN_DEADLINE:
            continue
        db = str(r.get("source_db") or "")
        fms = str(r.get("fms_name") or db).strip() or db
        for emp in {p.strip().upper() for p in str(r.get("doer_code") or "").split(",")} & wanted:
            kind_label = "MOM" if db.lower() == "mom" else f"FMS {fms}"
            out.append(_item("fms", emp, r.get("task_id"), r.get("task_name"), due, kind_label[:40], db))
    return out


def _sign_items(codes, errors):
    from features import sign_desk
    try:
        rows = sign_desk.open_requests()
    except tasks.mcp_client.NotConnected:
        raise
    except Exception as exc:  # noqa: BLE001
        errors.append(f"Sign Desk: {str(exc)[:100]}")
        return []
    out = []
    for c in codes:
        to_sign, to_review = sign_desk.waiting_for({c}, rows)
        for r in to_sign:
            out.append(_item("sign", c, r["id"], r.get("subject"), None))
        for r in to_review:
            out.append(_item("review", c, r["id"], r.get("subject"), None))
    return out


def gather(codes, now, errors=None):
    """{code: [item]} of everything pending today for these codes."""
    errors = [] if errors is None else errors
    day = now.date()
    items = _task_items(codes, day, errors) + _fms_items(codes, day, errors) + _sign_items(codes, errors)
    by = {}
    for it in items:
        by.setdefault(it["emp"], []).append(it)
    return by


def ordered(items, now):
    """Overdue first (oldest first), then today by time, then undated (Sign Desk)."""
    seen, out = set(), []
    for it in items:
        k = (it["kind"], it["id"], it.get("db"))
        if k not in seen:
            seen.add(k)
            out.append(it)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    def key(it):
        d = it["due"]
        if d is None:
            return (2, datetime.max, it["kind"])
        return (0 if d < start else 1, d, it["kind"])
    return sorted(out, key=key)


# ── the message ─────────────────────────────────────────────────────────────
def _when_txt(it, now):
    d = it["due"]
    if d is None:
        return ""
    if d.date() < now.date():
        return f"⚠ {d:%d %b} "
    return f"{d:%H:%M} " if (d.hour or d.minute) and (d.hour, d.minute) != (23, 59) else ""


def text(name, items, now, checklist_note=False):
    first = (" " + name.split()[0].title()) if (name or "").split() else ""
    shown = items[:LIST_MAX]
    over = sum(1 for it in items if it["due"] and it["due"].date() < now.date())
    head = f"🌅 Good morning{first}! Your day, {now:%a %d %b}: {len(items)} pending"
    head += f" ({over} overdue)" if over else ""
    lines = [head, ""]
    for k, it in enumerate(shown, 1):
        lines.append(f"{k}. {_when_txt(it, now)}{it['task']} ({it['label']})")
    if len(items) > LIST_MAX:
        lines.append(f"_…and {len(items) - LIST_MAX} more: ask 'what is pending for me today'_")
    if checklist_note:
        lines.append("_(Your checklist for today came in its own message.)_")
    lines += ["", "Reply e.g. *done 1 3* or *need more time on 2* (with the new date); I'll confirm before "
                  "saving. *DONE ALL* marks today's checklist done.",
              "_Ho gaya to 'done 1 3' likho… / Hoye gele 'done 1 3' likho…_"]
    return "\n".join(lines)


def _ten(phone):
    from features import daily_checklist
    return daily_checklist._ten(phone)


def run_job(now):
    import store
    import whatsapp
    from features import daily_checklist, pc_desk
    if not on():
        return 0
    day = now.date()
    try:
        if day in pc_desk._holidays():
            log.info("my day: holiday, nothing sent")
            return 0
    except tasks.mcp_client.NotConnected:
        raise
    except Exception:  # noqa: BLE001
        pass
    allow = _allow_list()
    if allow:
        codes = set(allow)
    elif os.environ.get("MY_DAY_AUDIENCE", "users").strip().lower() == "all":
        codes = None                   # decided by who has something pending
    else:
        codes = daily_checklist._recent_bot_users()
    if codes is None:
        emps = tasks._q("SELECT UPPER(TRIM(Emp_Code)) AS c FROM alcovedb_2024.Employee_Master "
                        "WHERE UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE'", limit=5000)
        codes = {str(r.get("c") or "") for r in emps}
    codes = {c for c in codes if tasks._CODE_RE.match(c)}
    if not codes:
        return 0
    errors = []
    by = gather(codes, now, errors)
    if errors:
        log.warning("my day: sources not read: %s", "; ".join(errors)[:300])
    people = daily_checklist._people(by)
    per_phone = {}
    for code in sorted(by):
        p = people.get(code)
        if p:
            slot = per_phone.setdefault(p["wa"], {"name": p["name"], "items": []})
            slot["items"] += by[code]
    sent, cap, today = 0, _max_sends(), day.isoformat()
    for wa, p in sorted(per_phone.items()):
        if sent >= cap:
            log.warning("my day: cap %d reached, %d not sent", cap, len(per_phone) - sent)
            break
        ten = _ten(wa)
        if (store.get(KEY + ten) or {}).get("date") == today:
            continue                                   # already sent today
        nudge = store.get(daily_checklist.NUDGE_KEY + ten) or {}
        nudged = nudge.get("date") == today and nudge.get("by") != NAME
        items = [it for it in p["items"] if not (nudged and it["kind"] == "checklist")]
        items = ordered(items, now)
        if not items:
            continue
        msg = text(p["name"], items, now, checklist_note=nudged)
        try:
            whatsapp.send_text(wa, msg, f"ea-myday-{day:%Y%m%d}-{ten}", priority="normal")
        except Exception as exc:  # noqa: BLE001 - one bad number must not stop the rest
            log.warning("my day to %s… failed: %s", ten[:4], exc)
            continue
        store.put(KEY + ten, {"date": today, "at": time.time(), "items": [
            {"n": k, "kind": it["kind"], "id": it["id"], "db": it.get("db"), "task": it["task"],
             "label": it["label"]} for k, it in enumerate(items[:LIST_MAX], 1)]})
        if not nudged:                                 # replaces the 09:30 checklist nudge
            store.put(daily_checklist.NUDGE_KEY + ten, {
                "date": today, "by": NAME, "at": time.time(),
                "ids": [it["id"] for it in items if it["kind"] == "checklist"]})
        sent += 1
    log.info("my day: %d sent", sent)
    return sent


# ── the reply ───────────────────────────────────────────────────────────────
def _stage(scope, phone, kind, its, action, new_date, remarks, decision, values):
    """Stage ONE change for these items (same kind). Returns the prepare_* result."""
    import actions
    if kind == "checklist":
        if action == "more_time":
            raise tasks.ScopeError("A checklist item has no new date to give: it is done or not done.")
        return actions.prepare_checklist_done(scope, phone, [it["id"] for it in its][:50])
    it = its[0]
    if kind == "delegation":
        return actions.prepare_delegation_update(scope, phone, it["id"],
                                                 "Revision" if action == "more_time" else "Complete",
                                                 remarks, new_date)
    if kind == "ticket":
        if action == "more_time" and not new_date:
            raise tasks.ScopeError("Give the new completion date (and time) for the ticket.")
        return actions.prepare_ticket_update(scope, phone, it["id"],
                                             "Extend" if action == "more_time" else "Complete", remarks, new_date)
    if kind == "fms" and str(it.get("db") or "").lower() == "mom":
        return actions.prepare_mom_update(scope, phone, [it["id"]],
                                          "revise" if action == "more_time" else "done", new_date)
    if kind == "fms":
        if action == "more_time":
            raise tasks.ScopeError("An FMS step's deadline can't be moved from here: ask the PC desk or the "
                                   "step's HOD.")
        return actions.prepare_fms_submit(scope, phone, it["db"], it["id"], decision or "", remarks or "",
                                          values or {})
    raise tasks.ScopeError("Sign Desk files are signed in the portal: use the reference with "
                           "prepare_signdesk_sign_link (to sign) or prepare_signdesk_review (EA).")


def reply(scope, phone, numbers, action="done", new_date="", remarks="", decision="", values=None):
    import store
    from features import daily_checklist
    action = "more_time" if str(action or "").lower() in ("more_time", "more time", "extend", "revise") else "done"
    today = tasks.now().date().isoformat()
    saved = store.get(KEY + _ten(phone))
    if not saved or saved.get("date") != today:
        nudge = store.get(daily_checklist.NUDGE_KEY + _ten(phone)) or {}
        if action == "done" and nudge.get("date") == today and nudge.get("by") != NAME:
            return daily_checklist.nudge_done(scope, phone, numbers=numbers)
        return {"my_day_list": None,
                "note": "No My Day message was sent to this number today. Use get_tasks / get_fms_pending "
                        "and the ids from them."}
    items = saved.get("items") or []
    nums = list(dict.fromkeys(int(x) for x in (numbers or [])))
    if not nums:
        raise tasks.ScopeError("Give the item numbers from the My Day message.")
    bad = [x for x in nums if x < 1 or x > len(items)]
    if bad:
        raise tasks.ScopeError(f"The My Day list had items 1 to {len(items)}; there is no "
                               + ", ".join(map(str, bad)) + ".")
    picked = [items[x - 1] for x in nums]
    sign = [it for it in picked if it["kind"] in ("sign", "review")]
    rest = [it for it in picked if it["kind"] not in ("sign", "review")]
    # groups in order: all checklist items together (one batch), then one item at a time
    groups = []
    ck = [it for it in rest if it["kind"] == "checklist"]
    if ck:
        groups.append(("checklist", ck))
    groups += [(it["kind"], [it]) for it in rest if it["kind"] != "checklist"]
    skipped, out = [], None
    while groups and out is None:
        kind, its = groups.pop(0)
        try:
            out = _stage(scope, phone, kind, its, action, new_date, remarks, decision, values)
        except tasks.ScopeError as exc:
            for it in its:
                skipped.append({"number": it["n"], "task": it["task"], "why": str(exc)})
    res = dict(out) if out else {"nothing_staged": True}
    if groups:
        res["still_to_do"] = {"numbers": [it["n"] for _, its in groups for it in its],
                              "how": "After the asker's YES (or NO), call my_day_reply again with these "
                                     "numbers: only one change can wait for confirmation at a time."}
    if skipped:
        res["skipped"] = skipped
    if sign:
        res["sign_desk"] = [{"number": it["n"], "ref": it["id"], "subject": it["task"],
                             "what": "to sign" if it["kind"] == "sign" else "to review as EA"} for it in sign]
        res["sign_desk_how"] = ("Signing is done in the portal: offer prepare_signdesk_sign_link(ref) for a "
                                "private view & sign link, or prepare_signdesk_review for the EA.")
    return res


def run(scope, phone, name, args, state):
    if name == "my_day_reply":
        return reply(scope, phone, args.get("numbers"), args.get("action") or "done", args.get("new_date", ""),
                     args.get("remarks", ""), args.get("decision", ""), args.get("values"))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = [features.Job(JOB_NAME, when, run_job)]
