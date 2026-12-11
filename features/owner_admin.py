"""
Owner admin: the bot's owner monitors and controls the bot from WhatsApp.

Who: only an OWNER, the same rule as bot.is_owner(person, phone): an emp code
(or alias) in config.OWNER_CODES, or the asking phone in config.ADMIN_PHONES.
The tool list is built from the scope alone (features.tools_for has no
phone), so the `who` rule sees the emp codes (and scope.phone, if a later
tasks.scope_for sets it); an owner known ONLY by ADMIN_PHONES should also have
their emp code in OWNER_CODES to be offered these tools. Every tool call and
every confirmed action re-checks owner status (codes and phone).

Tools
  owner_bot_stats(period)            messages in / answered / silent / skipped /
                                     errors, unique users, top askers, themes,
                                     unanswered and error examples (trimmed)
  owner_usage_today                  who used the bot today, how many times
  owner_prepare_pause / _resume      YES-confirmed: set / clear store.PAUSE_KEY
                                     (while paused the bot answers only owners)
  owner_jobs                         scheduled jobs: env flag, switched off,
                                     last run
  owner_prepare_job_switch           YES-confirmed: store.JOBS_OFF_KEY

Privacy: message texts in the log are other employees' messages; they are
shown only to the owner, trimmed (TRIM chars). Phone numbers are never shown:
people are named (Employee_Master name, else their WhatsApp display name).
"""

import os
import re
import time
from datetime import datetime, timedelta

import config
import features
import store
import tasks

NAME = "owner_admin"
TRIM = 80
FOREVER = 4102444800.0            # 01-Jan-2100: "until resumed"
MAX_PAUSE_MIN = 30 * 24 * 60

PROMPT = ("- Owner controls (only the bot's owner gets these tools): 'bot stats' / 'how is the bot doing' "
          "-> owner_bot_stats (period today / yesterday / 24h / week / month); 'who used you today' -> "
          "owner_usage_today; 'pause bot 1 hour' / 'stop answering till I say' -> owner_prepare_pause "
          "(minutes, or until_resumed=true), 'resume bot' -> owner_prepare_resume; 'which jobs run' -> "
          "owner_jobs; 'turn off nudge' / 'switch on PC list' / 'stop all jobs' -> owner_prepare_job_switch "
          "(job name from owner_jobs, or 'all'). Pause / resume / job switches need the owner's YES. "
          "Never show phone numbers; quoted messages are already trimmed, keep them short.")


# ── who is the owner ────────────────────────────────────────────────────────
def _codes(me):
    return {str(c).strip().upper() for c in [(me or {}).get("emp_code"), *((me or {}).get("aliases") or [])] if c}


def owner_codes_hit(codes):
    return bool({str(c).strip().upper() for c in codes if c} & config.OWNER_CODES)


def is_owner(scope, phone=None):
    """bot.is_owner, for a scope (not imported from bot: bot imports the world)."""
    phone = (phone or getattr(scope, "phone", None) or "")
    return owner_codes_hit(_codes(scope.me)) or re.sub(r"\D", "", phone) in config.ADMIN_PHONES


def _who(scope):
    return is_owner(scope)


def _require(scope, phone):
    if not is_owner(scope, phone):
        raise tasks.ScopeError("Only the bot's owner can do that.")


def owner_phones():
    """Where owner alerts go: ADMIN_PHONES plus each OWNER_CODES employee's WhatsApp number."""
    import actions
    out = set(config.ADMIN_PHONES)
    for code in sorted(config.OWNER_CODES):
        try:
            emp = actions.employee(code)
        except Exception:  # noqa: BLE001 - a bad code / unreachable DB: the others still count
            emp = None
        if emp and emp.get("wa"):
            out.add(emp["wa"])
    return sorted(p for p in out if p)


# ── the message log ─────────────────────────────────────────────────────────
def _now_ts():
    return time.time()


def _local_midnight_ts(d):
    return datetime(d.year, d.month, d.day, tzinfo=tasks.TZ).timestamp()


def period_bounds(period):
    """(since_ts, until_ts, label)."""
    p = (period or "today").strip().lower()
    now_ts = _now_ts()
    today = datetime.fromtimestamp(now_ts, tasks.TZ).date()
    if p in ("today", ""):
        return _local_midnight_ts(today), now_ts, f"today ({today:%d %b})"
    if p == "yesterday":
        y = today - timedelta(days=1)
        return _local_midnight_ts(y), _local_midnight_ts(today), f"yesterday ({y:%d %b})"
    if p in ("24h", "last_24h", "day"):
        return now_ts - 86400, now_ts, "last 24 hours"
    if p in ("week", "7d", "last_7_days"):
        return now_ts - 7 * 86400, now_ts, "last 7 days"
    if p in ("month", "30d", "last_30_days"):
        return now_ts - 30 * 86400, now_ts, "last 30 days"
    raise tasks.ScopeError("period must be today, yesterday, 24h, week or month.")


def rows_between(since, until):
    return [dict(r) for r in store.conn().execute(
        "SELECT received_at, phone, name, emp_code, kind, text_in, outcome, detail FROM messages_log "
        "WHERE received_at >= ? AND received_at < ? ORDER BY received_at", (since, until))]


def counts(rows):
    c = {"in": len(rows), "answered": 0, "silent": 0, "skipped": 0, "errors": 0, "processing": 0}
    key = {"replied": "answered", "silent": "silent", "skipped": "skipped", "error": "errors",
           "processing": "processing", "ignored": "skipped"}
    for r in rows:
        k = key.get(r.get("outcome") or "")
        if k:
            c[k] += 1
    c["unique_users"] = len({r.get("phone") for r in rows if r.get("phone")})
    return c


def _trim(s, n=TRIM):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _names(rows):
    """emp_code -> Employee_Master name (best effort; display names otherwise)."""
    codes = sorted({str(r["emp_code"]).strip().upper() for r in rows if r.get("emp_code")
                    and tasks._CODE_RE.match(str(r["emp_code"]).strip().upper())})
    if not codes:
        return {}
    try:
        return tasks.names_for(codes)
    except Exception:  # noqa: BLE001 - the log's display name is good enough
        return {}


def _who_label(r, names):
    code = str(r.get("emp_code") or "").strip().upper()
    if code:
        return names.get(code) or _trim(r.get("name"), 40) or code
    return (_trim(r.get("name"), 40) or "unknown") + " (not identified)"


def _at(ts):
    return datetime.fromtimestamp(ts, tasks.TZ).strftime("%d %b %H:%M")


THEMES = [
    ("checklist / tasks", r"check ?list|task|pending|kaam|kaj|overdue|to ?do"),
    ("delegations", r"delegat"),
    ("tickets", r"ticket|support"),
    ("FMS / process steps", r"\bfms\b|stage|submit|raise|process"),
    ("leave / attendance", r"leave|chhuti|chuti|attendance|absent|holiday"),
    ("reports / PDF / Excel", r"report|pdf|excel|xls|summary|dashboard|\bem\b"),
    ("sales / units", r"sale|booking|\bunit|hold|lead|walk.?in|quote|quotation"),
    ("purchase / bills", r"purchase|\bpo\b|bill|vendor|payment|indent"),
    ("site / quality", r"quality|snag|site|scaffold|curing|method statement"),
    ("sign desk / documents", r"sign|document|handover"),
    ("greetings / thanks", r"^\s*(hi|hello|hey|thanks|thank you|ok|okay|good (morning|evening|night))\b"),
]
_THEME_RX = [(n, re.compile(p, re.I)) for n, p in THEMES]


def theme_of(text):
    for n, rx in _THEME_RX:
        if rx.search(text or ""):
            return n
    return "other"


def bot_stats(period):
    since, until, label = period_bounds(period)
    rows = rows_between(since, until)
    names = _names(rows)
    c = counts(rows)
    askers, themes, silent_why = {}, {}, {}
    for r in rows:
        if r.get("emp_code"):
            w = _who_label(r, names)
            askers[w] = askers.get(w, 0) + 1
        if r.get("text_in"):
            t = theme_of(r["text_in"])
            themes[t] = themes.get(t, 0) + 1
        if r.get("outcome") == "silent":
            why = _trim(re.split(r"[:(]", r.get("detail") or "no reason", 1)[0], 50)
            silent_why[why] = silent_why.get(why, 0) + 1

    def top(d, n):
        return [{"name": k, "count": v} for k, v in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]

    def example(r):
        return {"at": _at(r["received_at"]), "who": _who_label(r, names), "outcome": r.get("outcome"),
                "message": _trim(r.get("text_in")) or f"({r.get('kind') or 'message'})",
                "why": _trim(r.get("detail"), 80)}

    unanswered = [r for r in rows if r.get("outcome") == "silent" and r.get("emp_code")
                  and "paused" not in (r.get("detail") or "")]
    errors = [r for r in rows if r.get("outcome") == "error"]
    return {"period": label, **c,
            "top_askers": top(askers, 5), "top_themes": top(themes, 6), "silent_reasons": top(silent_why, 4),
            "unanswered_examples": [example(r) for r in unanswered[-5:]],
            "error_examples": [example(r) for r in errors[-5:]],
            "avg_answer_time": "not recorded (the log keeps only the arrival time)",
            "note": "Message texts are other employees' messages: owner only, keep them short."}


def usage_today():
    since, until, label = period_bounds("today")
    rows = rows_between(since, until)
    names = _names(rows)
    by = {}
    for r in rows:
        if not r.get("emp_code"):
            continue
        w = _who_label(r, names)
        s = by.setdefault(w, {"name": w, "messages": 0, "answered": 0, "last": None})
        s["messages"] += 1
        s["answered"] += r.get("outcome") == "replied"
        s["last"] = _at(r["received_at"])
    people = sorted(by.values(), key=lambda s: (-s["messages"], s["name"]))
    unknown = sum(1 for r in rows if not r.get("emp_code"))
    return {"day": label, "people": len(people), "messages": sum(s["messages"] for s in people),
            "users": people[:40], **({"not_identified_messages": unknown} if unknown else {}),
            **({"note": f"Showing 40 of {len(people)}."} if len(people) > 40 else {})}


# ── pause ───────────────────────────────────────────────────────────────────
def _pause_state():
    until = store.paused_until()
    if not until:
        return "not paused"
    if until >= FOREVER - 1:
        return "paused until resumed"
    return f"paused until {_at(until)}"


def prepare_pause(scope, phone, args):
    forever = bool(args.get("until_resumed"))
    minutes = args.get("minutes")
    if not forever:
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            raise tasks.ScopeError("Say for how many minutes, or until resumed.")
        if not 1 <= minutes <= MAX_PAUSE_MIN:
            raise tasks.ScopeError(f"Minutes must be 1 to {MAX_PAUSE_MIN} (30 days); or pause until resumed.")
    what = "until you resume it" if forever else (
        f"for {minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"for {minutes} min")
    summary = (f"Pause the bot {what}.\n• While paused it answers only the owner(s); other messages are "
               f"logged and left unanswered.\n• Now: {_pause_state()}.")
    return features.propose(phone, NAME, "pause", {"minutes": None if forever else minutes,
                                                   "codes": sorted(_codes(scope.me))},
                            summary, scope.me["emp_code"])


def prepare_resume(scope, phone):
    if not store.paused_until():
        return {"status": "not_paused", "tell_asker": "The bot is not paused; nothing to resume."}
    return features.propose(phone, NAME, "resume", {"codes": sorted(_codes(scope.me))},
                            f"Resume the bot: answer everyone again (now {_pause_state()}).",
                            scope.me["emp_code"])


def _action_owner(params, actor, phone):
    return owner_codes_hit({actor, *(params.get("codes") or [])}) or \
        re.sub(r"\D", "", phone or "") in config.ADMIN_PHONES


def _do_pause(params, actor, phone):
    if not _action_owner(params, actor, phone):
        return "Not saved: only the bot's owner can pause it."
    m = params.get("minutes")
    until = FOREVER if m is None else _now_ts() + int(m) * 60
    store.put(store.PAUSE_KEY, until)
    return "Paused. " + ("I'll answer only the owner(s) until you say *resume bot*." if m is None
                         else f"Only the owner(s) are answered until {_at(until)}.")


def _do_resume(params, actor, phone):
    if not _action_owner(params, actor, phone):
        return "Not saved: only the bot's owner can resume it."
    store.delete(store.PAUSE_KEY)
    return "Resumed: the bot answers everyone again."


# ── jobs ────────────────────────────────────────────────────────────────────
# Env switch of each feature job (jobs default OFF unless noted). A Job may
# carry its own .flag / .flag_default (bot_health does).
JOB_FLAGS = {"checklist_nudge": ("CHECKLIST_NUDGE", "0"), "em_weekly_wa": ("EM_WEEKLY_WA", "0"),
             "pc_morning_list": ("PC_MORNING_LIST", "0"), "signdesk_reminder": ("SIGNDESK_REMINDER", "0"),
             "unit_hold_reminder": ("UNIT_HOLD_REMINDER", "0"),
             "subscriptions_run": ("SUBSCRIPTIONS", "1")}


def _flag_on(name, default):
    return (os.environ.get(name, default) or default).strip().lower() in ("1", "true", "yes", "on")


def job_flag(job):
    if getattr(job, "flag", None):
        return job.flag, _flag_on(job.flag, getattr(job, "flag_default", "0"))
    f = JOB_FLAGS.get(job.name)
    return (f[0], _flag_on(*f)) if f else (None, None)


def list_jobs():
    off = store.jobs_off()
    out = []
    for j in features.jobs():
        flag, on = job_flag(j)
        out.append({"name": j.name, "env_flag": flag, "env_on": on,
                    "switched_off_here": "*" in off or j.name in off,
                    "last_run": store.get(f"job.{j.name}") or "never"})
    return {"scheduler_enabled": bool(getattr(config, "JOBS_ENABLED", True)),
            "all_switched_off": "*" in off, "jobs": out,
            "note": "A job runs only when its env flag is on AND it is not switched off here. "
                    "Switching on here does not set an env flag."}


def _job_names():
    return [j.name for j in features.jobs()]


def _new_off(name, on, off, names):
    off = set(off)
    if name == "all":
        return [] if on else ["*"]
    if on:
        if "*" in off:
            off = (set(names) | off) - {"*"}
        off.discard(name)
    else:
        off.add(name)
    return sorted(off)


def _match_job(name, names):
    n = (name or "").strip().lower()
    if n in ("all", "*", "every", "all jobs"):
        return "all"
    if n in names:
        return n
    hits = [j for j in names if n and (n in j or n.replace(" ", "_") in j)]
    if len(hits) == 1:
        return hits[0]
    raise tasks.ScopeError("Which job? One of: " + ", ".join(names) + ", or 'all'."
                           if not hits else "That matches several jobs: " + ", ".join(hits) + ".")


def prepare_job_switch(scope, phone, args):
    names = _job_names()
    name = _match_job(args.get("name"), names)
    state = (args.get("state") or "").strip().lower()
    if state not in ("on", "off"):
        raise tasks.ScopeError("Say on or off.")
    on = state == "on"
    jobs = {j.name: j for j in features.jobs()}
    lines = [f"Switch {'ALL jobs' if name == 'all' else '*' + name + '*'} {state.upper()}."]
    if on and name != "all":
        flag, env_on = job_flag(jobs[name])
        if flag and not env_on:
            lines.append(f"• Note: its env flag {flag} is off, so it still won't run until that is set.")
    lines.append("• Now switched off: " + (", ".join(sorted(store.jobs_off())) or "none"))
    return features.propose(phone, NAME, "jobs", {"name": name, "on": on, "codes": sorted(_codes(scope.me))},
                            "\n".join(lines), scope.me["emp_code"])


def _do_jobs(params, actor, phone):
    if not _action_owner(params, actor, phone):
        return "Not saved: only the bot's owner can switch jobs."
    names = _job_names()
    name = params.get("name")
    if name != "all" and name not in names:
        return f"Not saved: there is no job {name!r} any more."
    new = _new_off(name, bool(params.get("on")), store.jobs_off(), names)
    store.put(store.JOBS_OFF_KEY, new)
    return (f"Done: {'all jobs' if name == 'all' else name} switched {'on' if params.get('on') else 'off'}. "
            f"Switched off now: {', '.join(new) or 'none'}.")


# ── tools ───────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "owner_bot_stats", "who": _who,
     "description": "OWNER ONLY. How the bot is doing over a period (today, yesterday, 24h, week, month): "
                    "messages in / answered / silent / skipped / errors, unique users, top askers, top "
                    "question themes, why it stayed silent, trimmed examples of unanswered and failed messages.",
     "input_schema": {"type": "object", "properties": {
         "period": {"type": "string", "enum": ["today", "yesterday", "24h", "week", "month"]}},
         "additionalProperties": False}},
    {"name": "owner_usage_today", "who": _who,
     "description": "OWNER ONLY. Who used the bot today and how many times (names, messages, answered, last time).",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "owner_prepare_pause", "who": _who,
     "description": "OWNER ONLY. Propose pausing the bot (it then answers only the owner) for `minutes`, or "
                    "until_resumed=true. The owner must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "minutes": {"type": "integer", "minimum": 1, "maximum": MAX_PAUSE_MIN},
         "until_resumed": {"type": "boolean"}}, "additionalProperties": False}},
    {"name": "owner_prepare_resume", "who": _who,
     "description": "OWNER ONLY. Propose ending a pause so the bot answers everyone again. Owner must reply YES.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "owner_jobs", "who": _who,
     "description": "OWNER ONLY. The bot's scheduled jobs (morning lists, nudges, reminders, health alerts): "
                    "env flag on?, switched off from WhatsApp?, last run.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "owner_prepare_job_switch", "who": _who,
     "description": "OWNER ONLY. Propose switching one scheduled job (name from owner_jobs; a clear part of "
                    "the name works, e.g. 'nudge') or 'all' on or off. Owner must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"}, "state": {"type": "string", "enum": ["on", "off"]}},
         "required": ["name", "state"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    _require(scope, phone)
    if name == "owner_bot_stats":
        return bot_stats(args.get("period") or "today")
    if name == "owner_usage_today":
        return usage_today()
    if name == "owner_prepare_pause":
        return prepare_pause(scope, phone, args)
    if name == "owner_prepare_resume":
        return prepare_resume(scope, phone)
    if name == "owner_jobs":
        return list_jobs()
    if name == "owner_prepare_job_switch":
        return prepare_job_switch(scope, phone, args)
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {"pause": _do_pause, "resume": _do_resume, "jobs": _do_jobs}
JOBS = []
