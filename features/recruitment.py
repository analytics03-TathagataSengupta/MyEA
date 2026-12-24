"""
HR recruitment (careers portal data, schema hrms) as the intrasite's HR Admin
portal shows it: New Intrasite V2/APP.py:63830-66100 (/hr_admin/...).

  openings      anyone: the careers feed's rule, jobs with status 'Open'
                (HRMS/models/job.py:22). Title, department, location, type,
                experience, openings -- never salary.
  manage        HR_PORTAL_ADMINS only (APP.py:63854, guard hradmin_required
                APP.py:63896): postings with counts (/hr_admin/jobs,
                APP.py:64463), a job's applications (/hr_admin/jobs/<id>,
                APP.py:64820) -- name, stage, applied date, experience,
                interview / score / integrity / HOD decision; never the
                candidate's e-mail, phone, address, CTC.
  status        /hr_admin/application/<id>/status (APP.py:65354) via
                _hr_set_app_status (APP.py:64017): applications.status +
                application_events (visible) + _hrms_notify (APP.py:63958):
                hrms.notifications + queued hrms.notification_deliveries
                (e-mail, WhatsApp if opted in) that the careers portal's job
                delivers to the candidate.
  verdict       /hr_admin/interview/<id>/verdict (APP.py:65791):
                interview_integrity.hr_verdict / hr_remark.

The job's hiring HOD (jobs.hod_emp_id) gets no access on the portal (HR
forwards and records the HOD's decision), so none here either. There is no
employee-referral flow in the portal (hrms.hod_referrals is HR forwarding a
candidate to a HOD), so referrals are left out.
"""

import re

import features
import tasks

NAME = "recruitment"
PROMPT = ("- Recruitment: recruitment_openings lists current job openings (anyone). The HR recruitment team "
          "also has recruitment_jobs, recruitment_applications and the prepare tools to move an application "
          "(the candidate is notified) or record an interview integrity verdict.")

# APP.py:63854 (AR002221 added 26 Oct 2026)
HR_PORTAL_ADMINS = {"AR000356", "AR001866", "AR002221", "AR000623"}
# APP.py:63868-63882
HR_STAGES = [("Submitted", "Application received"), ("UnderReview", "Under review"),
             ("Shortlisted", "Shortlisted"), ("Interview", "Interview"),
             ("Interviewed", "Interview complete"), ("Offer", "Offer"), ("Hired", "Hired")]
HR_CLOSED_STAGES = [("Rejected", "Not selected"), ("Withdrawn", "Withdrawn"), ("OnHold", "On hold")]
HR_STAGE_LABEL = dict(HR_STAGES + HR_CLOSED_STAGES)
VERDICTS = ("cleared", "concern", "confirmed", "not_reviewed")     # APP.py:65797
_DB = "hrms"
_CODE = re.compile(r"^[A-Za-z0-9_/-]{2,24}$")


def is_hr_admin(scope):
    return scope.me["emp_code"] in HR_PORTAL_ADMINS


_JOB = {"type": "string", "description": "Job id (number) or job code."}
TOOLS = [
    {"name": "recruitment_openings",
     "description": "Current job openings at Alcove (careers portal): title, department, location, type, "
                    "experience, number of openings. Optional search text (title / department / location).",
     "input_schema": {"type": "object", "properties": {"q": {"type": "string"}},
                      "additionalProperties": False}},
    {"name": "recruitment_jobs", "who": lambda s: bool(s.all_access or is_hr_admin(s)),
     "description": "HR recruitment team: all job postings (Open / Draft / Closed) with applicant, new and "
                    "hired counts. Use for the job id before recruitment_applications.",
     "input_schema": {"type": "object", "properties": {
         "status": {"type": "string", "enum": ["Open", "Draft", "Closed"]}, "q": {"type": "string"}},
         "additionalProperties": False}},
    {"name": "recruitment_applications", "who": lambda s: bool(s.all_access or is_hr_admin(s)),
     "description": "HR recruitment team: the applications for one job: candidate name, stage, applied date, "
                    "experience, interview status / score / integrity band and verdict, HOD decision. "
                    "No contact details. Optional stage filter.",
     "input_schema": {"type": "object", "properties": {
         "job": _JOB, "stage": {"type": "string", "enum": list(HR_STAGE_LABEL)}},
         "required": ["job"], "additionalProperties": False}},
    {"name": "recruitment_prepare_status", "who": is_hr_admin,
     "description": "HR recruitment team: propose moving an application to another stage (the candidate is "
                    "notified by e-mail / WhatsApp by the careers portal, with the note). Asker must say YES.",
     "input_schema": {"type": "object", "properties": {
         "application_id": {"type": "integer"},
         "status": {"type": "string", "enum": list(HR_STAGE_LABEL)},
         "note": {"type": "string", "description": "Shown to the candidate."}},
         "required": ["application_id", "status"], "additionalProperties": False}},
    {"name": "recruitment_prepare_verdict", "who": is_hr_admin,
     "description": "HR recruitment team: propose HR's integrity verdict on an AI interview "
                    "(cleared / concern / confirmed / not_reviewed) with a remark. Asker must say YES.",
     "input_schema": {"type": "object", "properties": {
         "interview_id": {"type": "integer"},
         "verdict": {"type": "string", "enum": list(VERDICTS)},
         "remark": {"type": "string"}},
         "required": ["interview_id", "verdict"], "additionalProperties": False}},
]


def _like(q):
    words = [w for w in re.sub(r"[^A-Za-z0-9 .&-]", " ", q or "").split() if w]
    return ("%" + "%".join(words) + "%") if words else ""


def _s(v):
    return str(v) if v is not None and not isinstance(v, (int, float, str)) else v


def _clean(r):
    return {k: _s(v) for k, v in r.items() if v not in (None, "")}


def openings(q=""):
    where = "j.status = 'Open'"
    like = _like(q)
    if like:
        where += (f" AND (j.title LIKE '{like}' OR j.department LIKE '{like}' OR j.location LIKE '{like}' "
                  f"OR j.skills LIKE '{like}')")
    rows = tasks._q("SELECT j.job_code, j.title, j.department, j.location, j.employment_type, j.workplace_type, "
                    "j.experience_label, j.qualification, j.openings, j.status, DATE(j.posted_at) AS posted_on "
                    f"FROM hrms.jobs j WHERE {where} ORDER BY j.posted_at DESC LIMIT 60", database=_DB, limit=60)
    return {"count": len(rows), "openings": [_clean(r) for r in rows],
            "apply_at": "https://careers.alcoverealty.in"}


def jobs(status="", q=""):
    where = []
    if status:
        if status not in ("Open", "Draft", "Closed"):
            raise tasks.ScopeError("status must be Open, Draft or Closed.")
        where.append(f"j.status = '{status}'")
    like = _like(q)
    if like:
        where.append(f"(j.title LIKE '{like}' OR j.job_code LIKE '{like}' OR j.department LIKE '{like}')")
    rows = tasks._q(
        "SELECT j.job_id, j.job_code, j.title, j.department, j.location, j.status, j.openings, "
        "DATE(j.posted_at) AS posted_on, alcovedb_2024.emp_name(j.hod_emp_id) AS hod, "
        "(SELECT COUNT(*) FROM hrms.applications a WHERE a.job_id=j.job_id) AS applicants, "
        "(SELECT COUNT(*) FROM hrms.applications a WHERE a.job_id=j.job_id AND a.status='Submitted') AS new, "
        "(SELECT COUNT(*) FROM hrms.applications a WHERE a.job_id=j.job_id AND a.status='Hired') AS hired "
        f"FROM hrms.jobs j {'WHERE ' + ' AND '.join(where) if where else ''} "
        "ORDER BY FIELD(j.status,'Open','Draft','Closed'), j.posted_at DESC LIMIT 80", database=_DB, limit=80)
    return {"count": len(rows), "jobs": [_clean(r) for r in rows]}


def _job(job):
    j = str(job or "").strip()
    if j.isdigit():
        where = f"job_id = {int(j)}"
    elif _CODE.match(j):
        where = f"job_code = '{j}'"
    else:
        raise tasks.ScopeError("Give the job id or job code (recruitment_jobs).")
    rows = tasks._q(f"SELECT job_id, job_code, title, status FROM hrms.jobs WHERE {where}", database=_DB, limit=1)
    if not rows:
        raise tasks.ScopeError(f"No job posting '{j}'.")
    return rows[0]


def applications(job, stage=""):
    jr = _job(job)
    where = f"a.job_id = {int(jr['job_id'])}"
    if stage:
        if stage not in HR_STAGE_LABEL:
            raise tasks.ScopeError("Unknown stage. Use one of: " + ", ".join(HR_STAGE_LABEL))
        where += f" AND a.status = '{stage}'"
    # APP.py:64842 query, minus contact / CTC / location columns.
    rows = tasks._q(
        "SELECT a.application_id, a.full_name, a.status, DATE(a.applied_at) AS applied_on, "
        "a.total_experience_years AS experience_years, a.notice_period_days, "
        "i.interview_id, i.status AS interview_status, e.overall_score, ii.band AS integrity_band, "
        "ii.hr_verdict AS integrity_verdict, "
        "(SELECT r.decision FROM hrms.hod_referrals r WHERE r.application_id=a.application_id "
        " ORDER BY r.created_at DESC LIMIT 1) AS hod_decision "
        "FROM hrms.applications a "
        "LEFT JOIN hrms.interviews i ON i.application_id = a.application_id "
        "LEFT JOIN hrms.interview_evaluations e ON e.interview_id = i.interview_id "
        "LEFT JOIN hrms.interview_integrity ii ON ii.interview_id = i.interview_id "
        f"WHERE {where} ORDER BY a.applied_at DESC LIMIT 150", database=_DB, limit=150)
    out = []
    for r in rows:
        c = _clean(r)
        c["stage"] = HR_STAGE_LABEL.get(r.get("status"), r.get("status"))
        out.append(c)
    return {"job": _clean(jr), "count": len(out), "applications": out}


def _app_row(application_id):
    rows = tasks._q("SELECT a.application_id, a.full_name, a.status, j.title FROM hrms.applications a "
                    f"JOIN hrms.jobs j ON j.job_id = a.job_id WHERE a.application_id = {int(application_id)}",
                    database=_DB, limit=1)
    if not rows:
        raise tasks.ScopeError(f"No application #{application_id}.")
    return rows[0]


def run(scope, phone, name, args, state):
    if name == "recruitment_openings":
        return openings(args.get("q", ""))
    if not (is_hr_admin(scope) or (scope.all_access and name in ("recruitment_jobs", "recruitment_applications"))):
        raise tasks.ScopeError("That is limited to the HR recruitment team.")
    if name == "recruitment_jobs":
        return jobs(args.get("status", ""), args.get("q", ""))
    if name == "recruitment_applications":
        return applications(args["job"], args.get("stage", ""))
    actor = scope.me["emp_code"]
    if name == "recruitment_prepare_status":
        to = (args.get("status") or "").strip()
        if to not in HR_STAGE_LABEL:                 # APP.py:65358 abort(400)
            raise tasks.ScopeError("Unknown stage. Use one of: " + ", ".join(HR_STAGE_LABEL))
        a = _app_row(args["application_id"])
        if a["status"] == to:
            raise tasks.ScopeError(f"Application #{a['application_id']} is already at {HR_STAGE_LABEL[to]}.")
        note = (args.get("note") or "").strip()[:500]
        lines = [f"Move *{a['full_name']}*'s application #{a['application_id']} ({a['title']})",
                 f"• From: {HR_STAGE_LABEL.get(a['status'], a['status'])}", f"• To: {HR_STAGE_LABEL[to]}"]
        if note:
            lines.append(f"• Note to the candidate: {note}")
        lines.append("• The candidate is notified (e-mail / WhatsApp) by the careers portal")
        return features.propose(phone, NAME, "status",
                                {"application_id": int(a["application_id"]), "to": to, "note": note,
                                 "seen_status": a["status"]}, "\n".join(lines), actor)
    if name == "recruitment_prepare_verdict":
        v = (args.get("verdict") or "").strip()
        if v not in VERDICTS:
            raise tasks.ScopeError("Verdict must be cleared, concern, confirmed or not_reviewed.")
        iid = int(args["interview_id"])
        rows = tasks._q("SELECT ii.interview_id, ii.band, ii.hr_verdict, ap.full_name, j.title "
                        "FROM hrms.interview_integrity ii JOIN hrms.interviews i ON i.interview_id = ii.interview_id "
                        "JOIN hrms.applications ap ON ap.application_id = i.application_id "
                        f"JOIN hrms.jobs j ON j.job_id = i.job_id WHERE ii.interview_id = {iid}",
                        database=_DB, limit=1)
        if not rows:
            raise tasks.ScopeError(f"Interview #{iid} has no integrity record to give a verdict on.")
        r = rows[0]
        remark = (args.get("remark") or "").strip()[:500]
        lines = [f"Integrity verdict for *{r['full_name']}* ({r['title']}), interview #{iid}",
                 f"• Risk band: {r.get('band')}", f"• Verdict: {r.get('hr_verdict')} → {v}"]
        if remark:
            lines.append(f"• Remark: {remark}")
        return features.propose(phone, NAME, "verdict", {"interview_id": iid, "verdict": v, "remark": remark},
                                "\n".join(lines), actor)
    raise tasks.ScopeError("Unknown tool.")


# ── confirmed writes ────────────────────────────────────────────────────────
def _check_admin(actor):
    import writes
    if str(actor or "").upper() not in HR_PORTAL_ADMINS:
        raise writes.WriteError("That is limited to the HR recruitment team.")


def _hrms_notify(cur, applicant_id, type_, title, body="", link="", job_id=None, application_id=None,
                 interview_id=None, channels=("email", "whatsapp")):
    """APP.py:63958 _hrms_notify, statement for statement: the in-app row
    plus 'queued' deliveries the careers portal's job sends. Failures are
    swallowed (a notification must never undo the HR action)."""
    import logging
    now = tasks.now()
    try:
        cur.execute("""
            INSERT INTO hrms.notifications
                (applicant_id, type, title, body, link, job_id, application_id,
                 interview_id, is_read, created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,0,%s)
        """, (applicant_id, type_[:40], title[:180], (body or "")[:500],
              (link or "")[:255], job_id, application_id, interview_id, now))
        notification_id = cur.lastrowid
        cur.execute("SELECT email, phone, whatsapp_opt_in FROM hrms.applicants "
                    "WHERE applicant_id=%s", (applicant_id,))
        who = cur.fetchone() or {}
        for channel in channels:
            dest = who.get("email") if channel == "email" else who.get("phone")
            if not dest:
                continue
            if channel == "whatsapp" and not who.get("whatsapp_opt_in"):
                continue
            cur.execute("""
                INSERT INTO hrms.notification_deliveries
                    (notification_id, applicant_id, channel, destination,
                     state, attempts, queued_at)
                VALUES (%s,%s,%s,%s,'queued',0,%s)
            """, (notification_id, applicant_id, channel, dest[:255], now))
        return notification_id
    except Exception:  # noqa: BLE001
        logging.getLogger("features.recruitment").exception("candidate notify failed (applicant=%s)", applicant_id)
        return None


def _set_status(params, actor, phone):
    """APP.py:65354 -> _hr_set_app_status (APP.py:64017), in one transaction."""
    import writes
    _check_admin(actor)
    to = params["to"]
    if to not in HR_STAGE_LABEL:
        raise writes.WriteError("Unknown stage.")
    aid, note = int(params["application_id"]), (params.get("note") or "")[:500]
    with writes.tx() as cur:
        cur.execute("""
            SELECT a.application_id, a.applicant_id, a.job_id, a.status, j.title
              FROM hrms.applications a JOIN hrms.jobs j ON j.job_id = a.job_id
             WHERE a.application_id = %s FOR UPDATE
        """, (aid,))
        row = cur.fetchone()
        if not row:
            raise writes.WriteError(f"Application #{aid} no longer exists.")
        if row["status"] == to:
            return f"Already at {HR_STAGE_LABEL[to]} — nothing changed."
        if params.get("seen_status") and row["status"] != params["seen_status"]:
            raise writes.WriteError(f"It moved to {HR_STAGE_LABEL.get(row['status'], row['status'])} meanwhile; "
                                    "check again.")
        now = tasks.now()
        cur.execute("UPDATE hrms.applications SET status=%s, updated_at=%s "
                    "WHERE application_id=%s", (to, now, aid))
        cur.execute("""
            INSERT INTO hrms.application_events
                (application_id, from_status, to_status, note, actor_type,
                 actor_emp_code, is_visible, created_at)
            VALUES (%s,%s,%s,%s,'hr',%s,1,%s)
        """, (aid, row["status"], to, note, actor[:20], now))
        label = HR_STAGE_LABEL.get(to, to)
        _hrms_notify(cur, row["applicant_id"], "application_status", f"{row['title']} — {label}",
                     note or f"Your application has moved to {label}.", f"/my/applications/{aid}",
                     job_id=row["job_id"], application_id=aid)
    return f"Moved to {label}. The candidate has been notified."


def _verdict(params, actor, phone):
    """APP.py:65791 hr_admin_interview_verdict."""
    import writes
    _check_admin(actor)
    v = params["verdict"]
    if v not in VERDICTS:
        raise writes.WriteError("Unknown verdict.")
    iid = int(params["interview_id"])
    with writes.tx() as cur:
        cur.execute("SELECT interview_id FROM hrms.interview_integrity WHERE interview_id=%s FOR UPDATE", (iid,))
        if not cur.fetchone():
            raise writes.WriteError(f"Interview #{iid} has no integrity record.")
        cur.execute("UPDATE hrms.interview_integrity SET hr_verdict=%s, hr_remark=%s "
                    "WHERE interview_id=%s", (v, (params.get("remark") or "")[:500], iid))
    return "Verdict recorded."


ACTIONS = {"status": _set_status, "verdict": _verdict}
JOBS = []
