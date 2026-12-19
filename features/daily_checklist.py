"""
Daily checklist: any day's list, the earlier backlog, and the 09:30 nudge.

The most common use of the bot (Dec 2026): "Amar ajker check list done kore
dao" -> "Yes"; "Porsu amar check list ki ache"; "Is there any pending
previously". Reading needs no new tool: tasks.get_tasks already takes
period='range' with any date_from / date_to, future dates included
(tasks.period_range only clips the start at EM_START), so this module only
adds prompt hints for it. One catch it states: status='pending' carries old
open delegations / tickets into today (open_carry), but NOT checklist items
(tasks._checklist has no carry), so the backlog must be asked as a range.

JOB checklist_nudge (OFF unless CHECKLIST_NUDGE=1): Monday to Saturday from
09:30 IST (with MY_DAY on, My Day replaces it for the people it reaches: see
features/my_day.py), one WhatsApp to each person with open checklist items today,
numbered, ending "Reply DONE ALL or the numbers". The numbered ids are kept
per number (store "nudge.checklist.<last 10 digits>"), so the reply goes
through the normal model: daily_checklist_nudge_done maps "DONE ALL" / "1 3"
to the ids and stages actions.prepare_checklist_done, the same YES-confirmed
mark-done as everywhere else (portal rule: only the item's own doer,
APP.py:11035 /update_checklist and :11086 /update_checklist_bulk).

Env:
  CHECKLIST_NUDGE=1              turn the job on (default off)
  CHECKLIST_NUDGE_CODES=AR..,..  pilot allow-list of employee codes (optional)
  CHECKLIST_NUDGE_AUDIENCE       'users' (default: only people who messaged
                                 the bot in the last 30 days) or 'all'
  CHECKLIST_NUDGE_MAX            at most this many messages a day (default 300)
"""

import logging
import os
import re
import time

import features
import tasks

log = logging.getLogger("features.daily_checklist")

NAME = "daily_checklist"
LIST_MAX = 15                     # lines in one nudge; DONE ALL still covers the rest
NUDGE_KEY = "nudge.checklist."

PROMPT = """- Checklist for ANY day: get_tasks(source='checklist', period='range', date_from=D, \
date_to=D) works for future days too. 'porsu' (Bengali) / 'parso' (Hindi) = day after tomorrow when \
asked about what is coming ('ki ache', 'kya hai'); 'next Monday' etc.: work the date out from Now. \
Earlier backlog ('pending previously', 'aager kono baki', 'pehle ka pending'): get_tasks(source='checklist', \
status='pending', period='range', date_from=<30 days ago>, date_to=<yesterday>) (at most 92 days; nothing \
before 1 Apr 2026). status='pending' carries old delegations / tickets into today but NOT checklist \
items, so 'any pending checklist now' = today's pending + that backlog.
- Mark done: for 'mark all done' / 'ajker checklist done kore dao' / 'sab done kar do' prefer \
daily_prepare_bulk_close(kind='checklist', select='all_today' or 'all_open') (one step, skips \
items already done); prepare_checklist_done is for ids from a list you showed.
- Morning checklist message: Mon-Sat the bot may send a numbered list of today's open checklist items \
ending 'Reply DONE ALL or the numbers'. A short reply like 'DONE ALL', 'done all', 'all done', 'sob \
done', 'sab ho gaya', or just numbers ('1 3', '1,2,4', 'done 2 and 5') with no other context is the \
answer to it: call daily_checklist_nudge_done (all=true, or numbers), then read the summary back and \
ask YES. If it says there was no morning list, use today's get_tasks checklist instead."""

TOOLS = [
    {"name": "daily_checklist_nudge_done",
     "description": "Answer to the bot's morning checklist message: maps 'DONE ALL' or the item numbers "
                    "of that numbered list to today's checklist items and stages marking them done (the "
                    "asker then replies YES). Items already done or not the asker's are skipped and listed.",
     "input_schema": {"type": "object", "properties": {
         "all": {"type": "boolean", "description": "true for DONE ALL."},
         "numbers": {"type": "array", "items": {"type": "integer"},
                     "description": "Item numbers from the morning list (1 = first)."}},
         "additionalProperties": False}},
]


def _ten(phone):
    d = re.sub(r"\D", "", str(phone or ""))
    return d[-10:] if len(d) >= 10 else d


# ── the reply to a nudge ────────────────────────────────────────────────────
def nudge_done(scope, phone, all_=False, numbers=None):
    import actions
    import store
    today = tasks.now().date().isoformat()
    n = store.get(NUDGE_KEY + _ten(phone))
    if not n or n.get("date") != today:
        return {"morning_list": None,
                "note": "No morning checklist message was sent to this number today. Use get_tasks "
                        "(source='checklist', period='today') and the ids from it."}
    ids = [str(i) for i in n.get("ids") or []]
    if not all_ and n.get("by") == "my_day":
        # The morning message today was My Day: its numbers are My Day's.
        from features import my_day
        return my_day.reply(scope, phone, numbers, "done")
    if not all_:
        nums = [int(x) for x in (numbers or [])]
        if not nums:
            raise tasks.ScopeError("Say DONE ALL or give the item numbers from the morning list.")
        bad = [x for x in nums if x < 1 or x > len(ids)]
        if bad:
            raise tasks.ScopeError(f"The morning list had items 1 to {len(ids)}; there is no "
                                   + ", ".join(map(str, bad)) + ".")
        ids = [ids[x - 1] for x in dict.fromkeys(nums)]
    ids = [i for i in ids if i.isdigit()]
    if not ids:
        raise tasks.ScopeError("Nothing to mark.")
    rows = tasks._q("SELECT id, UPPER(TRIM(EMP_ID)) AS emp, task_name, actual_date "
                    f"FROM alcove_checklist.checklist_data WHERE id IN ({','.join(ids)})",
                    database="alcove_checklist", limit=len(ids) + 5)
    by = {str(r.get("id")): r for r in rows}
    me = scope.me["emp_code"]
    ok, skipped = [], []
    for i in ids:
        r = by.get(i)
        if not r:
            skipped.append({"id": i, "why": "not found"})
        elif r.get("actual_date") not in (None, "", "None"):
            skipped.append({"id": i, "task": r.get("task_name"), "why": "already done"})
        elif r.get("emp") != me and not scope.all_access:
            skipped.append({"id": i, "task": r.get("task_name"), "why": "not yours (only its doer can mark it)"})
        else:
            ok.append(i)
    if not ok:
        return {"nothing_to_mark": True, "skipped": skipped}
    rest = ok[50:]                         # actions.prepare_checklist_done takes at most 50
    out = actions.prepare_checklist_done(scope, phone, ok[:50])
    if rest:
        out["not_included"] = (f"{len(rest)} more item(s) are not in this batch (50 at a time); after YES, "
                               "the asker can say DONE ALL again for the rest.")
    if skipped:
        out["skipped"] = skipped
    return out


def run(scope, phone, name, args, state):
    if name == "daily_checklist_nudge_done":
        return nudge_done(scope, phone, bool(args.get("all")), args.get("numbers"))
    raise tasks.ScopeError("Unknown tool.")


# ── the 09:30 nudge job ─────────────────────────────────────────────────────
def _flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _allow_list():
    raw = os.environ.get("CHECKLIST_NUDGE_CODES", "")
    return {c.strip().upper() for c in raw.split(",") if tasks._CODE_RE.match(c.strip().upper())}


def _max_sends():
    try:
        return max(1, int(os.environ.get("CHECKLIST_NUDGE_MAX", "300")))
    except ValueError:
        return 300


def _recent_bot_users(days=30):
    """Employee codes that messaged the bot in the last `days` (messages_log)."""
    import store
    rows = store.conn().execute(
        "SELECT DISTINCT emp_code FROM messages_log WHERE emp_code IS NOT NULL AND received_at >= ?",
        (time.time() - days * 86400,)).fetchall()
    return {str(r["emp_code"]).upper() for r in rows}


def nudge_when(now):
    """Mon-Sat, 09:30 to 10:29 IST (runs once a day: scheduler key). With My
    Day on (features.my_day), it waits until My Day has run, and then skips
    everyone My Day reached (My Day writes this nudge's store key)."""
    if not (_flag("CHECKLIST_NUDGE") and now.weekday() != 6 and (9, 30) <= (now.hour, now.minute) < (10, 30)):
        return False
    try:
        from features import my_day
        return not my_day.holds_nudge(now)
    except Exception:  # noqa: BLE001 - My Day missing or broken: the nudge still goes
        log.exception("checklist nudge: My Day check failed")
        return True


def _open_today(day):
    rows = tasks._q(f"""
        SELECT c.id, UPPER(TRIM(c.EMP_ID)) AS emp, c.task_name, c.dates
          FROM alcove_checklist.checklist_data c
         WHERE c.dates >= '{day:%Y-%m-%d} 00:00:00' AND c.dates <= '{day:%Y-%m-%d} 23:59:59'
           AND c.actual_date IS NULL AND COALESCE(TRIM(c.Action), '') = ''
         ORDER BY c.EMP_ID, c.dates, c.id
    """, database="alcove_checklist", limit=6000)
    by = {}
    for r in rows:
        if tasks._CODE_RE.match(str(r.get("emp") or "")):
            by.setdefault(r["emp"], []).append(r)
    return by


def _people(codes):
    """{code: {name, wa}}: active only. The number is the one tasks.identify
    matches a sender by (Whatsapp, else Contact_number), so their reply is
    recognised; it is never shown to anyone."""
    import actions
    out = {}
    codes = sorted(codes)
    for i in range(0, len(codes), 200):
        rows = tasks._q("SELECT Emp_Code, Person_Accountable AS name, "
                        "COALESCE(NULLIF(TRIM(Whatsapp),''), Contact_number) AS wa "
                        "FROM alcovedb_2024.Employee_Master "
                        f"WHERE Emp_Code IN ({tasks._in_list(codes[i:i + 200])}) "
                        "AND UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE'", limit=250)
        for r in rows:
            wa = actions._wa_digits(r.get("wa"))
            if wa:
                out[str(r["Emp_Code"]).strip().upper()] = {"name": (r.get("name") or "").strip(), "wa": wa}
    return out


_TEXT = {
    "en": ("🌅 Good morning{name}! Your checklist for today ({day}): {n} open\n",
           "_…and {more} more (DONE ALL covers them too)_\n",
           "\nReply *DONE ALL* or the numbers (e.g. *1 3*) to mark them done.\n"
           "_Ho gaya ho to DONE ALL likho… / Hoye gele DONE ALL likho…_"),
    "bn": ("🌅 সুপ্রভাত{name}! আজকের চেকলিস্ট ({day}): {n}টি বাকি\n",
           "_…আরও {more}টি (DONE ALL লিখলে সবগুলো হবে)_\n",
           "\nসব হয়ে গেলে *DONE ALL* লিখুন, বা যেগুলো হয়েছে তাদের নম্বর (যেমন *1 3*)।"),
    "hi": ("🌅 सुप्रभात{name}! आज की चेकलिस्ट ({day}): {n} बाकी\n",
           "_…और {more} (DONE ALL से सब हो जाएँगे)_\n",
           "\nसब हो गया तो *DONE ALL* लिखिए, या जो हो गए उनके नंबर (जैसे *1 3*)।"),
}


def nudge_text(name, day, items, lang="en"):
    head, more_t, tail = _TEXT.get(lang) or _TEXT["en"]
    first = (" " + name.split()[0].title()) if (name or "").split() else ""
    lines = [head.format(name=first, day=f"{day:%a %d %b}", n=len(items))]
    for k, r in enumerate(items[:LIST_MAX], 1):
        due = tasks._d(r.get("dates"))
        t = f" ({due:%H:%M})" if due and (due.hour or due.minute) else ""
        lines.append(f"{k}. {str(r.get('task_name') or '').strip()[:80]}{t}\n")
    if len(items) > LIST_MAX:
        lines.append(more_t.format(more=len(items) - LIST_MAX))
    lines.append(tail)
    return "".join(lines)


def nudge_run(now):
    import store
    import whatsapp
    if not _flag("CHECKLIST_NUDGE"):
        return 0
    day = now.date()
    by = _open_today(day)
    allow = _allow_list()
    if allow:
        by = {c: v for c, v in by.items() if c in allow}
    if os.environ.get("CHECKLIST_NUDGE_AUDIENCE", "users").strip().lower() != "all":
        users = _recent_bot_users()
        by = {c: v for c, v in by.items() if c in users}
    people = _people(by)
    per_phone = {}                         # one message per number (a person may hold several codes)
    for code in sorted(by):
        p = people.get(code)
        if p:
            slot = per_phone.setdefault(p["wa"], {"name": p["name"], "items": []})
            slot["items"] += by[code]
    sent, cap = 0, _max_sends()
    for wa, p in sorted(per_phone.items()):
        if sent >= cap:
            log.warning("checklist nudge: cap %d reached, %d not sent", cap, len(per_phone) - sent)
            break
        key = NUDGE_KEY + _ten(wa)
        if (store.get(key) or {}).get("date") == day.isoformat():
            continue                       # already nudged today
        lang = store.get("lang:" + wa) or store.get("lang:" + _ten(wa)) or "en"
        text = nudge_text(p["name"], day, p["items"], lang)
        try:
            whatsapp.send_text(wa, text, f"ea-nudge-{day:%Y%m%d}-{_ten(wa)}")
        except Exception as exc:  # noqa: BLE001 - one bad number must not stop the rest
            log.warning("checklist nudge to %s… failed: %s", _ten(wa)[:4], exc)
            continue
        store.put(key, {"date": day.isoformat(), "ids": [str(r["id"]) for r in p["items"]], "at": time.time()})
        sent += 1
    log.info("checklist nudge: %d sent", sent)
    return sent


ACTIONS = {}
JOBS = [features.Job("checklist_nudge", nudge_when, nudge_run)]
