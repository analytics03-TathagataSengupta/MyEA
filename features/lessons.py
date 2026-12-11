"""
2-minute portal lessons for new joiners (Dec 2026).

Each lesson is built at run time from sections of knowledge/together_we_can_guide.md
(guide._load(), so an edit to the guide shows up in the lessons), cut to the
numbered steps and rules (about 2 minutes of reading), plus one fixed check
question whose answer is stated in those same sections. FMS lessons point to
the live flow / signed flowchart tools (fms_flow, send_signed_flowchart).

Tools (everyone):
  lesson_list                 the lessons, and which the asker has done
  lesson_get(topic)           one lesson: steps + the check question (no answer);
                              the model presents it in the asker's language
  lesson_answer(topic, answer) checks the answer (letter, option text or the key
                              words), explains, records progress
  lesson_stop                 'STOP' to the daily new-joiner lessons

Progress per number in the store: "lesson.<last 10 digits>" =
  {"done": {topic: true/false (last check)}, "nj": {"sent": [topics], "last": date,
   "stopped": bool}}

JOB lesson_new_joiner (OFF unless LESSONS_NEW_JOINERS=1): Monday to Saturday
from 11:30 (once a day; company holidays skipped), every active employee whose
joining date (alcovedb_2024.Employee_Master.DOJ, text "YYYY-MM-DD" or
"DD-MM-YYYY": New Intrasite V2/APP.py:38157) is within the last 30 days gets the
next lesson of NEW_JOINER_ORDER, at most 10 in all, until they reply STOP
(lesson_stop). The joining date is only used to choose who gets lessons; it is
never put in any message or tool result. At most LESSONS_MAX (default 50)
messages a day.
"""

import logging
import os
import re
import time
from datetime import date, datetime, timedelta

import features
import tasks

log = logging.getLogger("features.lessons")

NAME = "lessons"
KEY = "lesson."
MAX_NEW_JOINER = 10
JOIN_DAYS = 30
MAX_LINES = 14
MAX_CHARS = 1500

# id -> title, guide sections ("## Top" or "## Top › ### Sub" as guide paths),
# check (question, options, index of the right one, key words, why), related hint.
LESSONS = {
    "login": {
        "title": "Logging in and finding your way",
        "sections": ["Login, Home and Side Menu › How to log in", "Login, Home and Side Menu › Home page (Dashboard)"],
        "check": ("How do you sign in to Together We Can?",
                  ["With a password HR gives you", "With your Employee ID and a one-time code sent by SMS and email",
                   "With your WhatsApp number only"], 1, ["code", "otp", "one time", "one-time"],
                  "There is no password: type your Employee ID, click Send code, enter the one-time code."),
    },
    "pending_dashboard": {
        "title": "Your Pending Dashboard",
        "sections": ["Pending Dashboard (Master Pending)"],
        "check": ("Which of these is NOT on the Pending Dashboard?",
                  ["FMS steps", "Support Tickets", "Delegations"], 2, ["delegation"],
                  "Delegation has its own dashboard; the Pending Dashboard covers FMS, tickets, checklist, "
                  "ERP bill, gate, RFI."),
    },
    "checklist": {
        "title": "Checklist: mark your routine tasks done",
        "sections": ["Checklist › How to mark done (single or bulk)", "Checklist › On time vs delayed",
                     "Checklist › How tasks appear"],
        "check": ("Your checklist task was planned for 18:00. You finished at 17:00 but clicked Mark Done at "
                  "19:00. How is it counted?",
                  ["On Time", "Delayed"], 1, ["delayed", "late", "delay"],
                  "The done time is the moment you click, not when you finished, so mark tasks done at once."),
    },
    "delegation": {
        "title": "Delegation: giving and finishing one-off tasks",
        "sections": ["Delegation › Who may delegate to whom", "Delegation › How to create a delegation (New Delegation)",
                     "Delegation › How to complete or revise (Pending tab)"],
        "check": ("Can a delegation's target date be a Sunday?",
                  ["Yes", "No"], 1, ["no", "not", "cannot", "can't"],
                  "Sundays and past dates cannot be picked."),
    },
    "support_ticket": {
        "title": "Support Tickets: ask a colleague to fix something",
        "sections": ["Support Ticket › How to raise a ticket", "Support Ticket › How to close (complete) a ticket"],
        "check": ("When raising a ticket, what is the earliest completion date you can pick?",
                  ["Today", "Tomorrow", "Any date, even a Sunday"], 1, ["tomorrow", "next day", "kal"],
                  "The date must be in the future and not a Sunday; the earliest is tomorrow."),
    },
    "fms_basics": {
        "title": "What an FMS is",
        "sections": ["FMS (FMS Engine) › What an FMS is", "FMS (FMS Engine) › How to find my pending step"],
        "check": ("In an FMS, what does a 'No' decision at a step usually do?",
                  ["Closes the task as complete", "Sends the task back for correction",
                   "Deletes the task"], 1, ["back", "correction", "rework", "return"],
                  "A 'No' usually sends the task back for correction."),
        "related": "To see a real FMS's steps ask the bot (fms_flow), or 'send me the signed flowchart of <FMS>' "
                   "(send_signed_flowchart).",
    },
    "fms_submit": {
        "title": "Submitting your FMS step",
        "sections": ["FMS (FMS Engine) › How to submit a step", "FMS (FMS Engine) › Who can submit"],
        "check": ("A step has no decision (the button says Done). Is a remark needed?",
                  ["Yes, a remark is required", "No, never"], 0, ["yes", "required", "need"],
                  "Without a decision the remark is required."),
        "related": "The bot can submit your step too: say 'submit my FMS step' and reply YES.",
    },
    "fms_time": {
        "title": "FMS deadlines and working hours",
        "sections": ["FMS (FMS Engine) › Planned time and working hours", "FMS (FMS Engine) › Flowchart and Signed Flowchart"],
        "check": ("How many working hours is 1 FMS day?",
                  ["8.5 hours", "24 hours", "10 hours"], 0, ["8.5", "8 .5", "eight and a half"],
                  "1 day = 8.5 working hours (Mon-Fri 10:00-18:30, Sat 10:00-16:30)."),
        "related": "Ask for any FMS's signed flowchart PDF: 'send me the signed flowchart of the Purchase FMS'.",
    },
    "leave": {
        "title": "Applying for leave",
        "sections": ["Leave › Where to apply", "Leave › Approval chain"],
        "check": ("In this portal, who approves your leave first?",
                  ["Your Reporting Manager", "The System Team", "Any colleague"], 0,
                  ["reporting manager", "manager", "rm"],
                  "A leave in the portal goes to your Reporting Manager."),
    },
    "em_report": {
        "title": "The EM Report (your weekly score)",
        "sections": ["EM Report"],
        "check": ("What does 'Work Not Done %' mean?",
                  ["Tasks done late ÷ total", "Tasks still pending ÷ total", "Tickets re-opened ÷ total"], 1,
                  ["pending"],
                  "Work Not Done % = pending ÷ total; done late is Work Not Done Ontime %."),
    },
    "whatsapp_bot": {
        "title": "Doing it on WhatsApp with the bot",
        "sections": ["Doing it on WhatsApp"],
        "check": ("The bot reads back a ticket it is about to raise. What do you reply to confirm?",
                  ["OK", "YES", "Send"], 1, ["yes"],
                  "Only YES confirms; anything else cancels. Nothing changes until you say YES."),
    },
    "mom": {
        "title": "MOM: meeting minutes and action items",
        "sections": ["MOM (Minutes of Meeting) › How to create a meeting and its tasks",
                     "MOM (Minutes of Meeting) › Dashboard and marking done"],
        "check": ("Who sees a MOM task on their MOM Dashboard?",
                  ["Only the doer", "The doer and the person who recorded the meeting", "Everyone"], 1,
                  ["recorded", "minuted", "both"],
                  "The doer, and the person who recorded the meeting so they can chase it."),
    },
}

NEW_JOINER_ORDER = ["login", "pending_dashboard", "checklist", "whatsapp_bot", "delegation", "support_ticket",
                    "fms_basics", "fms_submit", "fms_time", "leave"]

PROMPT = """- Portal lessons (2 minutes, for new joiners and anyone): 'teach me the portal', 'lesson on \
checklist' -> lesson_list / lesson_get(topic). Present the steps briefly in the asker's language (keep menu \
names as they are), end with the check question and its options; do NOT give the answer. Their reply to \
it -> lesson_answer(topic, answer); a bare 'A' / 'B' / 'C' with no other context answers the last daily \
lesson message -> lesson_answer(answer) without topic. 'STOP' / 'stop lessons' after a daily lesson message -> lesson_stop."""

TOOLS = [
    {"name": "lesson_list", "who": "all",
     "description": "The 2-minute portal lessons (topic id, title) and which the asker has passed.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "lesson_get", "who": "all",
     "description": "One 2-minute lesson on using the Together We Can portal: short steps from the official "
                    "guide and a one-question check (answer not included). Present it in the asker's language.",
     "input_schema": {"type": "object", "properties": {
         "topic": {"type": "string", "description": "Lesson id from lesson_list, or words like 'checklist'."}},
         "required": ["topic"], "additionalProperties": False}},
    {"name": "lesson_answer", "who": "all",
     "description": "Check the asker's answer to a lesson's question (a letter A/B/C, the option or own words).",
     "input_schema": {"type": "object", "properties": {
         "topic": {"type": "string", "description": "Lesson id; leave out for the last daily lesson sent."},
         "answer": {"type": "string"}},
         "required": ["answer"], "additionalProperties": False}},
    {"name": "lesson_stop", "who": "all",
     "description": "Stop the daily new-joiner lesson messages for the asker (they replied STOP).",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
]


# ── building lessons ────────────────────────────────────────────────────────
def _sections():
    import guide
    return guide._load()


def _match(want, secs):
    """Sections whose path starts with the wanted path ('Top › Sub' or 'Top')."""
    parts = [p.strip().lower() for p in want.split("›")]
    out = []
    for s in secs:
        path = [p.lower() for p in s["path"]][1:]          # [0] is the guide's own title
        if path[:len(parts)] == parts:
            out.append(s)
    return out


def _lines(text):
    """Steps and rules of a section: numbered lines and bullets, no headings."""
    out = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        s = s.replace("**", "*")
        if re.match(r"^(\d+\.|-)\s", s):
            out.append(s)
        elif not out:
            out.append(s)                        # the one-line "what it is" before the steps
    return out


def build(topic_id):
    spec = LESSONS[topic_id]
    secs = _sections()
    lines, used = [], 0
    for want in spec["sections"]:
        for s in _match(want, secs):
            head = s["path"][-1]
            body = _lines(s["text"])
            if not body:
                continue
            block = [f"_{head}_"] + body
            for b in block:
                if len(lines) >= MAX_LINES or used + len(b) > MAX_CHARS:
                    break
                lines.append(b)
                used += len(b)
    q, opts, _, _, _ = spec["check"]
    return {"topic": topic_id, "title": spec["title"], "minutes": 2, "steps": lines,
            "check": {"question": q, "options": [f"{chr(65 + i)}) {o}" for i, o in enumerate(opts)]},
            **({"related": spec["related"]} if spec.get("related") else {})}


def find_topic(topic):
    t = re.sub(r"[^a-z0-9 ]+", " ", str(topic or "").lower()).strip()
    if t.replace(" ", "_") in LESSONS:
        return t.replace(" ", "_")
    words = [w for w in t.split() if len(w) > 2 and w not in ("lesson", "the", "how", "portal", "about")]
    best, score = None, 0
    for k, spec in LESSONS.items():
        hay = (k.replace("_", " ") + " " + spec["title"] + " " + " ".join(spec["sections"])).lower()
        sc = sum(hay.count(w) for w in words)
        if sc > score:
            best, score = k, sc
    return best


def _has(text, phrase):
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(phrase.lower()) + r"(?![a-z0-9])", text))


def check_answer(topic_id, answer):
    """(correct, right option, why). A letter (A / b) / '(B)'), else the one
    option whose text the answer contains, else the right option's key words."""
    _, opts, right, keys, why = LESSONS[topic_id]["check"]
    a = re.sub(r"\s+", " ", str(answer or "").strip().lower())
    m = re.fullmatch(r"\(?([a-z])\)?[.)]?", a) or re.match(r"^(?:option\s+)?\(?([a-c])\)[\s.]", a)
    if m and ord(m.group(1)) - 97 < len(opts):
        ok = ord(m.group(1)) - 97 == right
    else:
        hits = [i for i, o in enumerate(opts) if _has(a, o)]
        if len(hits) == 1:
            ok = hits[0] == right
        else:
            ok = any(_has(a, k) for k in keys)
    return ok, f"{chr(65 + right)}) {opts[right]}", why


# ── progress ────────────────────────────────────────────────────────────────
def _ten(phone):
    d = re.sub(r"\D", "", str(phone or ""))
    return d[-10:] if len(d) >= 10 else d


def _prog(phone):
    import store
    v = store.get(KEY + _ten(phone))
    return v if isinstance(v, dict) else {"done": {}, "nj": {"sent": [], "last": None, "stopped": False}}


def _put_prog(phone, p):
    import store
    if _ten(phone):
        store.put(KEY + _ten(phone), p)


def run(scope, phone, name, args, state):
    if name == "lesson_list":
        done = _prog(phone)["done"] if phone else {}
        return {"lessons": [{"topic": k, "title": v["title"], "passed": done.get(k)} for k, v in LESSONS.items()],
                "note": "Each lesson takes about 2 minutes and ends with one question."}
    if name in ("lesson_get", "lesson_answer"):
        tid = find_topic(args.get("topic"))
        if not tid and name == "lesson_answer" and phone:
            sent = _prog(phone).get("nj", {}).get("sent") or []
            tid = sent[-1] if sent else None
        if not tid:
            raise tasks.ScopeError("No lesson on that. Topics: " + ", ".join(LESSONS))
        if name == "lesson_get":
            out = build(tid)
            out["tell_asker"] = ("Give these steps briefly in the asker's language, then the check question "
                                 "with its options. Do not reveal the answer.")
            return out
        ok, right, why = check_answer(tid, args.get("answer"))
        if phone:
            p = _prog(phone)
            p["done"][tid] = ok
            _put_prog(phone, p)
        nxt = next((k for k in LESSONS if k not in (_prog(phone)["done"] if phone else {})), None)
        return {"topic": tid, "correct": ok, "right_answer": right, "why": why,
                **({"next_lesson": nxt} if nxt else {})}
    if name == "lesson_stop":
        if not phone:
            raise tasks.ScopeError("Only from WhatsApp.")
        p = _prog(phone)
        p["nj"]["stopped"] = True
        _put_prog(phone, p)
        return {"stopped": True, "tell_asker": "No more daily lessons. They can still ask for any lesson."}
    raise tasks.ScopeError("Unknown tool.")


# ── new-joiner job ──────────────────────────────────────────────────────────
def _flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _cap():
    try:
        return max(1, int(os.environ.get("LESSONS_MAX", "50")))
    except ValueError:
        return 50


def parse_doj(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()[:19]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%d %b %Y"):
        try:
            return datetime.strptime(s if fmt.endswith("%S") else s[:11].strip(), fmt).date()
        except ValueError:
            continue
    return None


def new_joiners(today):
    """[{code, name, wa}] joined in the last 30 days (today included). DOJ is
    text in two formats, so the SQL narrows to the months involved and Python
    decides."""
    import actions
    months = {today.replace(day=1), (today - timedelta(days=JOIN_DAYS)).replace(day=1)}
    likes = []
    for m in sorted(months):
        likes += [f"DOJ LIKE '{m:%Y-%m}-%'", f"DOJ LIKE '%-{m:%m-%Y}%'", f"DOJ LIKE '%/{m:%m/%Y}%'"]
    rows = tasks._q("SELECT Emp_Code, Person_Accountable AS name, DOJ, "
                    "COALESCE(NULLIF(TRIM(Whatsapp),''), Contact_number) AS wa "
                    "FROM alcovedb_2024.Employee_Master "
                    "WHERE UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE' AND (" + " OR ".join(likes) + ")",
                    limit=500)
    out, seen = [], set()
    for r in rows:
        d = parse_doj(r.get("DOJ"))
        wa = actions._wa_digits(r.get("wa"))
        if not d or not wa or not (today - timedelta(days=JOIN_DAYS) <= d <= today) or wa in seen:
            continue
        seen.add(wa)
        out.append({"code": str(r.get("Emp_Code") or "").strip().upper(),
                    "name": (r.get("name") or "").strip(), "wa": wa})
    return out


def lesson_text(name, n, lesson):
    first = (" " + name.split()[0].title()) if (name or "").split() else ""
    lines = [f"📘 Hi{first}! Portal lesson {n} of {MAX_NEW_JOINER} (2 min): *{lesson['title']}*", ""]
    lines += [s for s in lesson["steps"]]
    if lesson.get("related"):
        lines += ["", "_" + lesson["related"] + "_"]
    lines += ["", "*Quick check:* " + lesson["check"]["question"]] + lesson["check"]["options"]
    letters = ", ".join(chr(65 + i) for i in range(len(lesson["check"]["options"])))
    lines += ["", f"Reply with {letters.rsplit(', ', 1)[0]} or {letters.rsplit(', ', 1)[-1]}. "
                  "Reply *STOP* for no more lessons.",
              "_Bangla te bolo / Hindi me batao: I will explain in your language._"]
    return "\n".join(lines)


def nj_when(now):
    return _flag("LESSONS_NEW_JOINERS") and now.weekday() != 6 and (now.hour, now.minute) >= (11, 30)


def nj_run(now):
    import whatsapp
    if not _flag("LESSONS_NEW_JOINERS"):
        return 0
    today = now.date()
    from features import pc_desk
    if today in pc_desk._holidays():
        return 0
    sent, cap = 0, _cap()
    for p in new_joiners(today):
        if sent >= cap:
            log.warning("lesson_new_joiner: cap %d reached", cap)
            break
        prog = _prog(p["wa"])
        nj = prog.setdefault("nj", {"sent": [], "last": None, "stopped": False})
        if nj.get("stopped") or nj.get("last") == today.isoformat() or len(nj.get("sent", [])) >= MAX_NEW_JOINER:
            continue
        tid = next((t for t in NEW_JOINER_ORDER if t not in nj["sent"]), None)
        if not tid:
            continue
        lesson = build(tid)
        try:
            whatsapp.send_text(p["wa"], lesson_text(p["name"], len(nj["sent"]) + 1, lesson),
                               f"ea-lesson-{today:%Y%m%d}-{_ten(p['wa'])}")
        except Exception as exc:  # noqa: BLE001
            log.warning("lesson to …%s failed: %s", _ten(p["wa"])[-4:], exc)
            continue
        nj["sent"].append(tid)
        nj["last"] = today.isoformat()
        nj["at"] = time.time()
        _put_prog(p["wa"], prog)
        sent += 1
    log.info("lesson_new_joiner: %d sent", sent)
    return sent


ACTIONS = {}
JOBS = [features.Job("lesson_new_joiner", nj_when, nj_run)]
