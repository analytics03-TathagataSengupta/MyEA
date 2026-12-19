"""
Process Change status for the person who raised it (owner, 19-Dec-2026:
"user level" features).

  * process_change_track: "where is my process change #1065" - the stage
    timeline of one request (visibility exactly as process_change_get:
    features.process_change._load_visible).
  * Job pc_status_wa (env PC_STATUS_WA=1, default off; every 10 minutes): the
    requester gets one short WhatsApp at each stage change of their request.

The stages, as the portal really moves a request (New Intrasite V2/APP.py):
  1. decided   director_decision_process_change (APP.py:22346): decision
               Accepted / Rejected (+ decision_remark), status Completed /
               Rejected; or an admin "Complete" (complete_task_process_change,
               APP.py:22263): status Completed with no decision = approved.
  2. in_progress  an approved request raises ONE delegation "[PC-<id>] Implement
               ..." to the System team (_pc_raise_delegation, APP.py:22934).
  3. fms_updated  the FMS Designer publishes a version whose note is
               "Process Change #<id> ..." (fms_designer.publish_version).
  4. signed    the signed flowchart & annexure PDF is uploaded against the
               request (alcovedb_2024.fms_signed_copy.pc_task_id,
               signed_flowcharts.py), or an admin uploads a new approved
               attachment (upload_approved_attachment, APP.py:22230).
  5. completed  that [PC-<id>] delegation is Complete.
A rejected request stops at 1.

Only requests created from 1-Dec-2026. Read-only: the only writes are the
bot's own store (what each requester has already been told).
"""

import logging
import os
import re
from datetime import date, datetime

import config
import features
import tasks

log = logging.getLogger("features.pc_status")

NAME = "pc_status"
FLAG = "PC_STATUS_WA"
SINCE = "2026-12-01 00:00:00"
STATE_KEY = "pc_status.state"
MAX_SENDS = 40                      # per run: a backlog never floods
ORDER = ("rejected", "approved", "in_progress", "fms_updated", "signed", "completed")

PROMPT = """- Process Change progress: "where is my process change 1065" / "PC 1065 ka kya hua" → \
process_change_track (stage timeline: decision, being changed in the FMS, FMS updated, signed flowchart \
& annexure, completed). The requester may also get these stage updates on WhatsApp automatically."""

_ROW_SQL = ("SELECT p.task_id, p.submit_emp_id, p.submitted_by, p.specialization, p.fms_name, "
            "p.checklist_requirement, p.nature_of_change, p.project, p.status, p.decision, p.decision_remark, "
            "alcovedb_2024.emp_name(p.decision_by) AS decided_by, alcovedb_2024.emp_name(p.submitted_by) AS raised_by, "
            "p.decision_date, p.approved_date, p.approved_attachment, p.decision_attachment, p.attachment_path, "
            "p.current_stage, p.created_at "
            "FROM process_change_request_form.tasks p WHERE p.is_view = 1")


def _flag(name=FLAG, default="0"):
    return (os.environ.get(name, default) or default).strip().lower() in ("1", "true", "yes", "on")


def _dt(v):
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "").replace("T", " ")[:19])
    except ValueError:
        return None


def _fmt(v):
    d = _dt(v)
    return d.strftime("%d %b %Y") if d else ""


def _s(v):
    return str(v or "").strip()


# ── facts about the requests ────────────────────────────────────────────────
def _safe(sql, database="alcovedb_2024", limit=2000):
    """An optional source (a table a portal creates on first use): unreadable = none."""
    try:
        return tasks._q(sql, database=database, limit=limit)
    except Exception as exc:  # noqa: BLE001
        log.info("pc_status: optional source unreadable: %s", str(exc)[:120])
        return []


def _facts(task_id=None):
    """(rows, deleg {pc: [row]}, signed {pc: [row]}, versions {pc: [row]}) for
    the requests since SINCE, or for one request."""
    one = int(task_id) if task_id is not None else None
    sql = _ROW_SQL + (f" AND p.task_id = {one}" if one else f" AND p.created_at >= '{SINCE}'")
    rows = tasks._q(sql + " ORDER BY p.task_id", database="process_change_request_form", limit=3000)
    tag = f"[PC-{one}]%" if one else "[PC-%"
    deleg = {}
    for r in _safe("SELECT d.task_id, d.task_name, d.status, UPPER(TRIM(d.emp_code)) AS emp, "
                   "alcovedb_2024.emp_name(d.emp_code) AS doer, d.first_complete_date, d.second_complete_date, "
                   "d.final_complete_date, d.created_at FROM alcovedb_2024.delegation_tasks d "
                   "JOIN (SELECT MAX(id) AS mid FROM alcovedb_2024.delegation_tasks "
                   f"WHERE task_name LIKE '{tag}' GROUP BY task_id) L ON L.mid = d.id"):
        m = re.match(r"\s*\[PC-(\d+)\]", _s(r.get("task_name")))
        if m and _s(r.get("status")) != "Cancel":
            deleg.setdefault(int(m.group(1)), []).append(r)
    signed = {}
    for r in _safe("SELECT s.pc_task_id, s.label, s.part, s.uploaded_at FROM alcovedb_2024.fms_signed_copy s "
                   "WHERE s.pc_task_id " + (f"= {one}" if one else "IS NOT NULL")):
        try:
            signed.setdefault(int(r.get("pc_task_id")), []).append(r)
        except (TypeError, ValueError):
            pass
    versions = {}
    like = f"Process Change #{one}%" if one else "Process Change #%"
    for r in _safe("SELECT v.version, v.published_at, v.note, f.title FROM alcovedb_2024.fms_version v "
                   "JOIN alcovedb_2024.fms_definition f ON f.fms_id = v.fms_id "
                   f"WHERE v.note LIKE '{like}' AND v.published_at >= '{SINCE}'"):
        m = re.match(r"\s*Process Change #(\d+)\b", _s(r.get("note")))
        if m:
            versions.setdefault(int(m.group(1)), []).append(r)
    return rows, deleg, signed, versions


def _requester(r):
    return (_s(r.get("submitted_by")) or _s(r.get("submit_emp_id"))).upper()


def _what(r):
    if _s(r.get("specialization")).upper() == "FMS":
        return "FMS: " + (_s(r.get("fms_name")) or "-")
    return "Checklist: " + (_s(r.get("checklist_requirement")) or _s(r.get("nature_of_change")) or "-")


def stages(r, deleg=(), signed=(), versions=()):
    """[(key, when, text)] the request has reached, in ORDER."""
    out = []
    decision, status = _s(r.get("decision")), _s(r.get("status"))
    remark = _s(r.get("decision_remark"))
    rem = f" Remark: \"{remark[:300]}\"" if remark else ""
    by = _s(r.get("decided_by"))
    if decision == "Rejected" or status == "Rejected":
        out.append(("rejected", r.get("decision_date"),
                    f"❌ Rejected by {by or 'the reporting director'} on {_fmt(r.get('decision_date'))}.{rem}"))
        return out
    if decision == "Accepted":
        out.append(("approved", r.get("decision_date"),
                    f"✅ Approved by {by or 'the reporting director'} on {_fmt(r.get('decision_date'))}.{rem}"))
    elif status == "Completed":
        out.append(("approved", r.get("approved_date"),
                    f"✅ Approved and closed by the Process Change team on {_fmt(r.get('approved_date'))}."))
    else:
        return out
    where = "the FMS" if _s(r.get("specialization")).upper() == "FMS" else "the checklist"
    live = [d for d in deleg if _s(d.get("status")) != "Cancel"]
    if live:
        d = live[-1]
        due = _fmt(d.get("second_complete_date") or d.get("first_complete_date"))
        out.append(("in_progress", d.get("created_at") or r.get("decision_date"),
                    f"🔧 Being changed in {where} now: {d.get('doer') or d.get('emp') or 'the System team'} "
                    f"({d.get('task_id')}" + (f", target {due}" if due else "") + ")."))
    if versions:
        v = versions[-1]
        out.append(("fms_updated", v.get("published_at"),
                    f"🛠 FMS updated: {_s(v.get('title')) or 'the FMS'} version {v.get('version')} published "
                    f"on {_fmt(v.get('published_at'))}."))
    files = {_s(r.get("decision_attachment")), _s(r.get("attachment_path"))} - {""}
    if signed:
        s = signed[-1]
        out.append(("signed", s.get("uploaded_at"),
                    f"📎 Signed flowchart & annexure attached ({_s(s.get('label')) or _s(s.get('part')) or 'PDF'}, "
                    f"{_fmt(s.get('uploaded_at'))})."))
    elif _s(r.get("approved_attachment")) and _s(r.get("approved_attachment")) not in files:
        out.append(("signed", r.get("approved_date"), "📎 Signed flowchart & annexure attached to the request."))
    done = [d for d in live if _s(d.get("status")) == "Complete"]
    if done:
        d = done[-1]
        out.append(("completed", d.get("final_complete_date"),
                    f"🏁 Completed: the change is done ({d.get('task_id')} closed"
                    + (f" on {_fmt(d.get('final_complete_date'))}" if d.get("final_complete_date") else "") + ")."))
    return out


def _all_stages(rows, deleg, signed, versions):
    return {int(r["task_id"]): stages(r, deleg.get(int(r["task_id"]), []), signed.get(int(r["task_id"]), []),
                                      versions.get(int(r["task_id"]), []))
            for r in rows if r.get("task_id") is not None}


# ── the tool ────────────────────────────────────────────────────────────────
def _now_text(r, st):
    keys = [k for k, _, _ in st]
    if not keys:
        return "Waiting for the reporting director's decision."
    last = keys[-1]
    return {"rejected": "Closed: rejected.",
            "approved": "Approved; waiting for the System team to start the change.",
            "in_progress": "Being changed now.",
            "fms_updated": "FMS changed; the signed flowchart & annexure is next.",
            "signed": "Signed flowchart & annexure attached; the change task closes next.",
            "completed": "Completed."}[last]


def track(scope, args):
    from features import process_change as pc
    base = pc._load_visible(scope, args.get("task_id"))      # same visibility as process_change_get
    tid = int(base["task_id"])
    rows, deleg, signed, versions = _facts(tid)
    r = rows[0] if rows else base
    st = stages(r, deleg.get(tid, []), signed.get(tid, []), versions.get(tid, []))
    timeline = [{"when": _fmt(r.get("created_at")),
                 "what": f"Raised by {_s(r.get('raised_by')) or _s(base.get('raised_by')) or _requester(r)}"}]
    timeline += [{"when": _fmt(w), "what": t} for _, w, t in st]
    return {"id": tid, "about": _what(r), "project": _s(r.get("project")) or None,
            "now": _now_text(r, st), "timeline": timeline,
            "link": f"{config.INTRASITE_URL}/dashboard_process_change"}


def run(scope, phone, name, args, state):
    if name == "process_change_track":
        return track(scope, args)
    raise tasks.ScopeError("Unknown tool.")


TOOLS = [
    {"name": "process_change_track", "who": "all",
     "description": "Where is a Process Change request: its stage timeline (raised, approved / rejected by the "
                    "director with remark, being changed in the FMS, FMS version published, signed flowchart & "
                    "annexure attached, completed) and what comes next. Same visibility as process_change_get.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}},
                      "required": ["task_id"], "additionalProperties": False}},
]


# ── the job ─────────────────────────────────────────────────────────────────
def message(r, new):
    lines = [f"📋 *Process Change #{r['task_id']}* ({_what(r)})"]
    lines += [t for _, _, t in new]
    lines.append("_Ask me \"where is my process change " + str(r["task_id"]) + "\" for the full timeline._")
    return "\n".join(lines)


def _send(r, new):
    """True = told (or nobody to tell); False = try again next run."""
    import actions
    import whatsapp
    code = _requester(r)
    emp = actions.employee(code) if code else None
    if not emp or not emp.get("wa"):
        log.info("pc_status: #%s requester %s has no WhatsApp number; skipped", r.get("task_id"), code or "?")
        return True
    try:
        whatsapp.send_text(emp["wa"], message(r, new), f"pcstatus-{r['task_id']}-{new[-1][0]}"[:190],
                           priority="normal")
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("pc_status: #%s send failed: %s", r.get("task_id"), exc)
        return False


def watch_run(now):
    import store
    if not _flag():
        return 0
    rows, deleg, signed, versions = _facts()
    by_id = {int(r["task_id"]): r for r in rows if r.get("task_id") is not None}
    reached = _all_stages(rows, deleg, signed, versions)
    st = store.get(STATE_KEY)
    if not isinstance(st, dict) or "told" not in st:          # first run: remember, tell nobody
        store.put(STATE_KEY, {"seeded_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                              "told": {str(k): [s[0] for s in v] for k, v in reached.items()}})
        return 0
    told, seeded = st["told"], _dt(st.get("seeded_at"))
    sent = 0
    for tid, have in reached.items():
        k = str(tid)
        if k not in told and seeded and (_dt(by_id[tid].get("created_at")) or seeded) < seeded:
            told[k] = [s[0] for s in have]                     # older than the watch: no history
            continue
        done = set(told.get(k) or [])
        new = [s for s in have if s[0] not in done]
        if not new:
            told.setdefault(k, [])
            continue
        if sent >= MAX_SENDS:
            break
        if _send(by_id[tid], new):
            told[k] = sorted(done | {s[0] for s in new}, key=ORDER.index)
            sent += 1
    st["told"] = told
    store.put(STATE_KEY, st)
    return sent


def _slot(now):
    return now.strftime("%Y-%m-%d %H:") + str(now.minute // 10)


_job = features.Job("pc_status_wa", lambda now: _flag(), watch_run, key=_slot)
_job.flag, _job.flag_default = FLAG, "0"          # read by features.owner_admin.job_flag
ACTIONS = {}
JOBS = [_job]
