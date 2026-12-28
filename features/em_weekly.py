"""
Weekly EM summary on WhatsApp: the WhatsApp version of New Intrasite V2's
em_weekly_mail.py (owner 28-Nov-2026; WhatsApp asked 11-Dec-2026).

Portal: em_weekly_mail.run() — every Saturday 18:30 IST, one mail per HOD
(an ACTIVE employee who is the HOD_ID of at least one ACTIVE employee), with
the EM Master List of the HOD and that team for the week (Monday - Sunday) of
the run, "reply for any discrepancies" (em_weekly_mail.py:1-20, :235-311).

FIGURES. The mail uses the EM Report's own rows
(APP._em_quality_combined_rows :8130 -> _em_employee_week_rows_legacy :7249,
every FMS step, MOM, PMS, Group D ...). That code can't be reproduced through
the read-only query path, so this is the BOT'S APPROXIMATION of the EM half:
Checklist, Delegation and Support Tickets counted with tasks.py's EM Report
rules, WND % = -(pending / total), WND on-time % = -(delayed / done)
(APP._em_pct :3975). The parts that ARE the portal's own:
  * the Quality column (Task NN | Return NN | QWND x.xx%), from
    features.quality (APP._quality_cumulative_lookup :8106),
  * a (-)Score entry replacing both WND values (APP._em_apply_scores :8726,
    alcovedb_2024.em_report_score),
  * the commitment for the week (APP._em_commitments_lookup :4048).
Every message says the EM counts are the bot's approximation.

Job em_weekly_wa: RETIRED 28-Dec-2026 - the portal sends the HODs the EM PDFs on WhatsApp instead.
Job em_midweek_wa: Wednesday 17:00 IST, each person's week so far and what is
still due before Sunday, only with EM_MIDWEEK=1 (default off; see below).
"""

import logging
import os
import re
from datetime import timedelta

import tasks
from features import Job
from features import quality

log = logging.getLogger("features.em_weekly")

NAME = "em_weekly"
PROMPT = ("- Weekly EM summary: em_weekly_summary gives the week's EM figures of the asker (an HOD: with "
          "their team), as the Saturday EM mail does; the EM counts are the bot's approximation.")

_COLL = "COLLATE utf8mb4_general_ci"
CHUNK = 150


def week_of(d):
    """em_weekly_mail.week_of: (monday, sunday) of the week containing d."""
    mon = d - timedelta(days=d.weekday())
    return mon, mon + timedelta(days=6)


def _pct(v):
    return "-" if v is None else f"{v * 100:.2f}%"


def _em_pct(part, denom):
    """APP._em_pct (blank_when_empty=False): 0.0 when nothing to divide."""
    if not denom or not part:
        return 0.0
    return -(part / denom)


def hods_and_teams():
    """em_weekly_mail._hods_and_teams: ACTIVE employees; HOD -> [team codes]."""
    rows = tasks._q("SELECT TRIM(e.Emp_Code) AS c, TRIM(e.Person_Accountable) AS n, TRIM(e.HOD_ID) AS hod "
                    "FROM alcovedb_2024.employee_master e WHERE e.STATUS = 'ACTIVE'", limit=5000)
    emps = {str(r["c"]).upper(): r for r in rows if r.get("c")}
    teams = {}
    for c, r in emps.items():
        h = str(r.get("hod") or "").strip().upper()
        if h and h in emps and h != c:
            teams.setdefault(h, []).append(c)
    return emps, teams


def _chunks(codes):
    codes = sorted(c for c in codes if tasks._CODE_RE.match(c))
    return [codes[i:i + CHUNK] for i in range(0, len(codes), CHUNK)]


def em_rows(codes, mon, sun):
    """{code: row} for the week, the bot's EM approximation + the portal's
    quality column, (-)Score and commitment."""
    fy, wn = quality.qc_fy_start(mon).year, quality.qc_week(mon)[0]
    per, errors = {c: {"total_task": 0, "done": 0, "delayed": 0} for c in codes}, []
    for part in _chunks(codes):
        # fetch_split: a week of checklist rows for 150 people passes _q's
        # 400-row cut, which silently dropped tasks from the counts.
        for label, fn in (("checklist", lambda c: tasks._checklist(c, mon, sun)),
                          ("delegation", lambda c: tasks._delegation(c, mon, sun, False)),
                          ("ticket", lambda c: tasks._tickets(c, mon, sun, False))):
            try:
                for t in tasks.fetch_split(fn, part):
                    p = per.get(t["emp"])
                    if p is not None:
                        p["total_task"] += 1
                        p["done"] += bool(t["done"])
                        p["delayed"] += bool(t["done"] and t["late"])
            except tasks.mcp_client.NotConnected:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{label}: {str(exc)[:100]}")
    qc, qerr = quality.cumulative_lookup(mon, sun, set(codes))
    errors += qerr
    scores, commits = {}, {}
    for part in _chunks(codes):
        try:
            for r in tasks._q(f"SELECT emp_code, week_num, score FROM alcovedb_2024.em_report_score "
                              f"WHERE fy_year = {fy} AND UPPER(TRIM(emp_code)) {_COLL} IN ({tasks._in_list(part)}) "
                              f"ORDER BY id", limit=2000):
                m = re.search(r"\d+", str(r.get("week_num") or ""))      # APP._em_score_week
                if m and int(m.group()) == wn:
                    scores[str(r["emp_code"]).strip().upper()] = float(r.get("score") or 0)
            for r in tasks._q(f"SELECT emp_code, commitment_score FROM alcovedb_2024.em_report_commitments "
                              f"WHERE fy_year = {fy} AND week_num = {wn} "
                              f"AND UPPER(TRIM(emp_code)) {_COLL} IN ({tasks._in_list(part)})", limit=2000):
                commits[str(r["emp_code"]).strip().upper()] = r.get("commitment_score")
        except tasks.mcp_client.NotConnected:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(f"scores / commitments: {str(exc)[:100]}")
    out = {}
    for c, p in per.items():
        pending = p["total_task"] - p["done"]
        r = dict(p, pending=pending, wnd_pct=_em_pct(pending, p["total_task"]),
                 wnd_ontime_pct=_em_pct(p["delayed"], p["done"]), q_label=quality.q_label(qc.get(c)),
                 commitment=commits.get(c))
        if c in scores:
            r["wnd_pct"] = r["wnd_ontime_pct"] = scores[c] / 100.0
            r["minus_score"] = scores[c]
        out[c] = r
    return {"fy_year": fy, "week_num": wn, "rows": out, "errors": errors}


def message(hod_name, people, names, data, mon, sun):
    lines = [f"EM Score – Week {data['week_num']} ({mon:%d %b} – {sun:%d %b %Y})",
             f"{hod_name} and team, {len(people)} employee(s):"]
    for c in people:
        r = data["rows"].get(c)
        if not r:
            continue
        lines.append(f"• {names.get(c, c)}: Total {r['total_task']}, Done {r['done']}, Pending {r['pending']}, "
                     f"Delayed {r['delayed']}, WND {_pct(r['wnd_pct'])}, WND on-time {_pct(r['wnd_ontime_pct'])}"
                     + (" ((-)Score entered)" if "minus_score" in r else "")
                     + f"; Quality {r['q_label']}"
                     + (f"; Commitment {r['commitment']}" if r.get("commitment") else ""))
    lines.append("Please reply for any discrepancies.")
    lines.append("(Total/Done/Pending/Delayed are the bot's count from Checklist, Delegation and Support "
                 "Tickets; the EM Report also counts FMS steps, MOM, PMS and Group D.)")
    return "\n".join(lines)


def summary(scope, who="", week="this"):
    today = tasks.now().date()
    d = today - timedelta(days=7) if str(week or "").lower() in ("last", "last_week", "previous") else today
    mon, sun = week_of(d)
    me = scope.me["emp_code"]
    if not who:
        if scope.is_hod:
            _emps, teams = hods_and_teams()
            people = [me] + sorted(c for c in teams.get(me, []) if scope.allows(c))
        else:
            people = [me]
    else:
        people = tasks.resolve_people(scope, who)
    if len(people) > 120:
        raise tasks.ScopeError("Too many people for one summary: name a person or a smaller group.")
    names = tasks.names_for(people)
    data = em_rows(people, mon, sun)
    return {"text": message(names.get(me, scope.me.get("name", me)), people, names, data, mon, sun),
            "week": f"Week - {data['week_num']}",
            "people": [dict(data["rows"][c], name=names.get(c, c), wnd_pct=_pct(data["rows"][c]["wnd_pct"]),
                            wnd_ontime_pct=_pct(data["rows"][c]["wnd_ontime_pct"])) for c in people],
            "notes": ["EM counts are the bot's approximation (Checklist, Delegation, Support Tickets); Quality, "
                      "(-)Score and commitment are the EM Report's own."],
            **({"sources_failed": data["errors"]} if data["errors"] else {})}


# ── the Saturday job ────────────────────────────────────────────────────────
def _on():
    return os.environ.get("EM_WEEKLY_WA", "").strip().lower() in ("1", "true", "yes", "on")


def when(now):
    """Saturday 18:30 IST (em_weekly_mail's schedule)."""
    return _on() and now.weekday() == 5 and now.hour == 18 and now.minute == 30


def key(now):
    return week_of(now.date())[0].isoformat()


def weekly_run(now):
    import actions
    if not _on():
        return []
    mon, sun = week_of(now.date())
    emps, teams = hods_and_teams()
    hods = sorted(teams, key=lambda c: emps[c].get("n") or "")
    everyone = sorted({c for h in hods for c in (h, *teams[h])})
    data = em_rows(everyone, mon, sun)
    names = {c: (emps[c].get("n") or c) for c in everyone}
    out = []
    for h in hods:
        people = [h] + sorted(teams[h], key=lambda c: names.get(c) or "")
        ok = actions.notify(h, message(names[h], people, names, data, mon, sun), f"em_weekly:{mon}:{h}")
        out.append((h, "sent" if ok else "skipped: no WhatsApp number"))
    return out


# ── the Wednesday mid-week preview (EM_MIDWEEK=1) ───────────────────────────
# Wednesday 17:00 IST, one WhatsApp per person: the EM figures of this week so
# far (tasks due Monday to today, em_rows above: the same approximation and
# the same (-)Score rule) and the tasks still due before Sunday ends.
#   EM_MIDWEEK=1               turn it on (default off)
#   EM_MIDWEEK_CODES=AR..,..   pilot allow-list (optional)
#   EM_MIDWEEK_AUDIENCE        'users' (default: messaged the bot in 30 days) or 'all'
#   EM_MIDWEEK_MAX             at most this many messages (default 300)
MID_KEY = "emmid."
MID_LIST = 8


def _mid_on():
    return os.environ.get("EM_MIDWEEK", "").strip().lower() in ("1", "true", "yes", "on")


def midweek_when(now):
    """Wednesday 17:00 to 17:59 IST (once a day: scheduler key)."""
    return _mid_on() and now.weekday() == 2 and now.hour == 17


def _mid_max():
    try:
        return max(1, int(os.environ.get("EM_MIDWEEK_MAX", "300")))
    except ValueError:
        return 300


def still_due(codes, now, sun):
    """{code: [task]} not done, due after `now` and by Sunday night."""
    out, errors = {}, []
    for part in _chunks(codes):
        for label, fn in (("checklist", lambda c: tasks._checklist(c, now.date(), sun)),
                          ("delegation", lambda c: tasks._delegation(c, now.date(), sun, False)),
                          ("ticket", lambda c: tasks._tickets(c, now.date(), sun, False))):
            try:
                for t in tasks.fetch_split(fn, part):
                    if t["done"] or t.get("shifted") or not t.get("planned") or t["planned"] <= now:
                        continue
                    out.setdefault(t["emp"], []).append(t)
            except tasks.mcp_client.NotConnected:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{label}: {str(exc)[:100]}")
    for v in out.values():
        v.sort(key=lambda t: t["planned"])
    return out, errors


def midweek_text(name, r, upcoming, week_num, mon, today):
    first = (" " + name.split()[0].title()) if (name or "").split() else ""
    lines = [f"📊 Hi{first}, your EM score so far this week (Week {week_num}, {mon:%a %d %b} – {today:%a %d %b}):"]
    if "minus_score" in r:
        lines.append(f"*{_pct(r['wnd_pct'])}* ((-)Score entered by management for this week)")
    else:
        lines.append(f"*{_pct(r['wnd_pct'])}* (WND) / *{_pct(r['wnd_ontime_pct'])}* on-time")
    lines.append(f"Done {r['done']} of {r['total_task']} · {r['pending']} pending · {r['delayed']} delayed")
    if upcoming:
        lines += ["", f"{len(upcoming)} task(s) still due before Sunday:"]
        for t in upcoming[:MID_LIST]:
            lines.append(f"• {t['planned']:%a %H:%M} {str(t.get('task') or '').strip()[:70]} ({t['source']})")
        if len(upcoming) > MID_LIST:
            lines.append(f"…and {len(upcoming) - MID_LIST} more: ask 'what is pending for me this week'")
    else:
        lines += ["", "Nothing else is due before Sunday."]
    lines += ["", "_The bot's approximation from Checklist, Delegation and Support Tickets due Monday to today "
                  "(0% is best); the EM Report also counts FMS steps, MOM, PMS and Group D._"]
    return "\n".join(lines)


def midweek_run(now):
    import store
    import whatsapp
    from features import daily_checklist
    if not _mid_on():
        return 0
    today = now.date()
    mon, sun = week_of(today)
    emps, _teams = hods_and_teams()
    codes = set(emps)
    allow = {c.strip().upper() for c in os.environ.get("EM_MIDWEEK_CODES", "").split(",")
             if tasks._CODE_RE.match(c.strip().upper())}
    if allow:
        codes &= allow
    if os.environ.get("EM_MIDWEEK_AUDIENCE", "users").strip().lower() != "all":
        codes &= daily_checklist._recent_bot_users()
    codes = sorted(c for c in codes if tasks._CODE_RE.match(c))
    if not codes:
        return 0
    data = em_rows(codes, mon, today)
    upcoming, errs = still_due(codes, now, sun)
    if data["errors"] or errs:
        log.warning("em midweek: sources not read: %s", "; ".join(data["errors"] + errs)[:300])
    people = daily_checklist._people(codes)
    sent, cap, seen = 0, _mid_max(), set()
    for c in codes:
        p, r = people.get(c), data["rows"].get(c)
        if not p or not r or p["wa"] in seen:
            continue
        if not r["total_task"] and not upcoming.get(c):
            continue                                   # nothing this week: no message
        if sent >= cap:
            break
        ten = daily_checklist._ten(p["wa"])
        if (store.get(MID_KEY + ten) or {}).get("date") == today.isoformat():
            continue
        seen.add(p["wa"])
        msg = midweek_text(p["name"] or emps[c].get("n") or "", r, upcoming.get(c, []), data["week_num"], mon, today)
        try:
            whatsapp.send_text(p["wa"], msg, f"ea-emmid-{today:%Y%m%d}-{ten}", priority="normal")
        except Exception as exc:  # noqa: BLE001 - one bad number must not stop the rest
            log.warning("em midweek to %s… failed: %s", ten[:4], exc)
            continue
        store.put(MID_KEY + ten, {"date": today.isoformat()})
        sent += 1
    return sent


TOOLS = [
    {"name": "em_weekly_summary", "who": "all",
     "description": "The weekly EM summary as the Saturday EM mail gives it: per person Total / Done / Pending / "
                    "Delayed, WND %, WND on-time %, Quality, commitment. Default: the asker (an HOD: with their "
                    "team) for this week. Read the 'text' back.",
     "input_schema": {"type": "object", "properties": {
         "who": {"type": "string", "description": "Omit for me (+ HOD team); 'team', a name or a code."},
         "week": {"type": "string", "enum": ["this", "last"]}},
         "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "em_weekly_summary":
        return summary(scope, args.get("who", ""), args.get("week") or "this")
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
# The Saturday text summary (em_weekly_wa) is retired (owner 28-Dec-2026: "EM Scores should also go in
# PDF not Text to HoDs ... in whatsapp pdf only go no text"): the portal's em_weekly_mail.py now sends
# each HOD the EM Master List + EM Task Details PDFs on WhatsApp with the Saturday mail, and the
# Reporting Directors and their EAs get theirs on Monday 09:00. weekly_run stays for reference only.
JOBS = [Job("em_midweek_wa", midweek_when, midweek_run)]
