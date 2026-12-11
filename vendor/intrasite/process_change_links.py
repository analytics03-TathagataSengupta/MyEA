"""
process_change_links.py - which FMS each Process Change request is about, so
every FMS dashboard can list its own requests (owner, 26-Nov-2026: "link all
the process change to FMS Dashboards").

  process_change_request_form.tasks.fms_keys  comma-separated fms_definition
      keys (an empty string = looked at, about no Intrasite FMS; NULL = not
      tagged yet). Backfilled by sql/process_change_fms_keys_2026-11-26.sql;
      a new FMS request is tagged on submit by guess_fms_keys() from its FMS
      Name (the text people type), and can be corrected in MySQL.

  Jinja global process_changes_for(fms_key) -> [row] for the dashboard's
      "Process Changes" button (fms_engine/_base.html): newest first, with the
      raiser's name and the approval / signed-copy links.
"""
import re
import time

TABLE = "process_change_request_form.tasks"

# Ordered: the first rules are the specific names; one request may name
# several FMS ("Task Creation FMS, Material creation FMS, ...") and gets all.
_RULES = [
    (r"triveni\s*-?\s*cam\s*petty|petty\s*cash.*triveni\s*cam|triveni\s*cam\s*petty", "petty_cash_triveni_cam"),
    (r"all\s*project\s*petty|^\s*petty\s*cash\s*(fms)?\s*$", "all_project_petty_cash_fms"),
    (r"material\s*creation.*triveni\s*-?\s*cam|material\s*creation\s*-\s*new\s*kolkata\s*triveni", "new_material_creation_triveni_fms"),
    (r"boq.*\bit\b|\bit\s*boq", "fms_boq_it"),
    (r"boq.*triveni\s*cam", "fms_boq_triveni_cam"),
    (r"\bboq\b", "fms_boq"),
    (r"estimation", "fms_estimation"),
    (r"(labour|material)s?\s*(/|&|and)?\s*(labour|material)?s?\s*modification|\bmerge\b", "labour_material_modification_merge"),
    (r"materials?\s*(and\s*labour\s*)?creation", "new_material_creation_fms"),
    (r"labour\s*creation", "new_labour_creation_fms"),
    (r"task\s*creation", "new_task_creation_fms"),
    (r"budget\s*-?\s*new|budget\s*release|modification\s*&\s*release", "budget_new_releases_fms"),
    (r"budget\s*(vs\s*)?actual.*sangam|sangam.*budget", "ba_sangam"),
    (r"budget\s*(vs\s*)?actual.*mall", "ba_triveni_mall"),
    (r"budget\s*(vs\s*)?actual.*triveni|consolidated\s*budget\s*triveni", "ba_triveni"),
    (r"budget\s*(vs\s*)?actual.*(duets|duet)", "ba_duets"),
    (r"budget\s*(vs\s*)?actual.*curve", "ba_curve"),
    (r"wo\b.*triveni\s*cam|work\s*order.*triveni\s*cam", "wo_new_amendment_requisition_triveni_cam"),
    (r"\bwo\b|work\s*order|amendment\s*requisition", "wo_new_amendment_requisition_all_project"),
    (r"contractor\s*finali[sz]ation", "fms_contractor_finalization_process"),
    (r"contractor\s*registration", "new_contractor_registration_fms"),
    (r"vendor\s*registration", "new_vendor_registration_fms"),
    (r"rate\s*approval|po\s*to\s*delivery|po\s*rectification|po\s*cancellation|purchase", "fms_purchase_full_process"),
    (r"recruitment", "hr_recruitment_process"),
    (r"joining", "hr_joining_fms"),
    (r"\bexit\b", "hr_exit_process"),
    (r"assets?\s*liabilit", "assets_liability_fms"),
    (r"documents?\s*hand", "documents_handed_over"),
    (r"ultra\s*emergency", "ultra_emergency_work"),
    (r"overhead", "fms_overhead_details_sangam"),
    (r"milaap|milap", "alcove_milaap"),
    (r"home\s*loan.*(booking|allotment)|(booking|allotment).*home\s*loan", "sales_booking_home_loan_fms"),
    (r"home\s*loan", "home_loan_process_fms"),
    (r"onboarding|on\s*boarding|\bcob\b", "sales_customer_onboarding_fms"),
    (r"planned\s*(client\s*)?site\s*visit|planned\s*client", "sales_planned_site_visit_fms"),
    (r"walk\s*-?\s*in|channel\s*partner", "direct_client_walk_in_fms"),
    (r"sales\s*agreement", "sales_agreement_fms"),
    (r"collection", "sales_collection_fms"),
]
_COMPILED = [(re.compile(p, re.I), k) for p, k in _RULES]


def guess_fms_keys(fms_name, problem=""):
    """Pure: the FMS keys a request's FMS Name names (problem text only when
    the name alone matches nothing)."""
    out = []
    for text in (fms_name or "", problem or ""):
        text = re.sub(r"[_\u200b]+", " ", str(text))
        for rx, key in _COMPILED:
            if rx.search(text) and key not in out:
                # "...BOQ IT" must not also count as the plain BOQ FMS
                if key == "fms_boq" and any(k in out for k in ("fms_boq_it", "fms_boq_triveni_cam")):
                    continue
                if key == "fms_purchase_full_process" and "fms_boq_it" in out:
                    continue
                out.append(key)
        if out:
            break
    # the specific FMS wins over its general namesake
    for specific, general in (("new_material_creation_triveni_fms", "new_material_creation_fms"),
                              ("sales_booking_home_loan_fms", "home_loan_process_fms"),
                              ("sales_planned_site_visit_fms", "direct_client_walk_in_fms")):
        if specific in out and general in out:
            out.remove(general)
    return out


_CACHE = {}
_TTL = 60


def _rows(fms_key):
    hit = _CACHE.get(fms_key)
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    from flask import current_app
    conn = current_app.config["_pc_links_connect"]()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT task_id, created_at, fms_name, problem, solution, status,
                           approved_attachment, decision_attachment, fms_file,
                           alcovedb_2024.emp_name(submitted_by) AS raised_by
                      FROM {TABLE}
                     WHERE is_view = 1 AND FIND_IN_SET(%s, REPLACE(COALESCE(fms_keys, ''), ' ', ''))
                     ORDER BY created_at DESC, task_id DESC""", (fms_key,))
            rows = cur.fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        r = dict(r) if isinstance(r, dict) else dict(zip(
            ("task_id", "created_at", "fms_name", "problem", "solution", "status",
             "approved_attachment", "decision_attachment", "fms_file", "raised_by"), r))
        docs = []
        for col, label in (("approved_attachment", "Approval"), ("decision_attachment", "Decision"), ("fms_file", "File")):
            v = str(r.get(col) or "").strip()
            if v and v not in [d["url"] for d in docs] and v not in [d.get("raw") for d in docs]:
                docs.append({"label": label, "raw": v,
                             "url": v if v.startswith("http") else "/static/fms_uploads/" + v})
        r["docs"] = docs
        out.append(r)
    _CACHE[fms_key] = (time.time(), out)
    return out


def process_changes_for(fms_key):
    """[row] of the Process Change requests tagged with this FMS (never raises:
    a dashboard must not fail over this list)."""
    try:
        return _rows(str(fms_key or "").strip())
    except Exception:  # noqa: BLE001
        return []


def tag_new_request(cur, task_id, fms_name, problem):
    """Called right after a new FMS process change is inserted."""
    keys = guess_fms_keys(fms_name, problem)
    cur.execute(f"UPDATE {TABLE} SET fms_keys = %s WHERE task_id = %s", (",".join(keys), task_id))


def init_process_change_links(app, connect):
    """connect() -> a DictCursor pymysql connection."""
    app.config["_pc_links_connect"] = connect
    app.jinja_env.globals["process_changes_for"] = process_changes_for


# ── Approved requests, for the signed-copy upload and FMS Engine publish ──
# (owner, 05-Dec-2026: a new signed flowchart and a new published version of
# an FMS must each name the Process Change request that approved it.)
APPROVED_SQL = "is_view = 1 AND (decision = 'Accepted' OR status = 'Completed') AND COALESCE(status, '') <> 'Rejected'"


def _dict(cur, row):
    if row is None or isinstance(row, dict):
        return row
    return dict(zip([c[0] for c in cur.description], row))


def approved_requests(cur, fms_key):
    """[row] approved / completed Process Change requests tagged with fms_key,
    newest first: task_id, created_at, fms_name, problem, decision_date,
    raised_by. `cur` is any DB-API cursor."""
    cur.execute(
        f"""SELECT task_id, created_at, fms_name, problem, decision_date,
                   alcovedb_2024.emp_name(submitted_by) AS raised_by
              FROM {TABLE}
             WHERE {APPROVED_SQL} AND FIND_IN_SET(%s, REPLACE(COALESCE(fms_keys, ''), ' ', ''))
             ORDER BY task_id DESC""", (fms_key,))
    return [_dict(cur, r) for r in cur.fetchall()]


def approved_request(cur, task_id):
    """The request if #task_id exists and is approved / completed, else None."""
    try:
        tid = int(str(task_id or "").strip().lstrip("#"))
    except ValueError:
        return None
    cur.execute(
        f"""SELECT task_id, fms_name, fms_keys, problem, decision, status,
                   approved_attachment, decision_attachment
              FROM {TABLE} WHERE task_id = %s AND {APPROVED_SQL}""", (tid,))
    return _dict(cur, cur.fetchone())


def request_label(r):
    """'#1055 · FMS - NEW WO ... · Raised by X' for a picker."""
    what = str(r.get("fms_name") or r.get("problem") or "").strip().replace("\n", " ")
    who = str(r.get("raised_by") or "").strip()
    return f"#{r['task_id']} · {what[:90]}" + (f" · {who}" if who else "")
