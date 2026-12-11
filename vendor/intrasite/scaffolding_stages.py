"""
scaffolding_stages.py - the Scaffolding module as a stage-update system
(owner 27-Nov-2026: "a stage update system like FMS"; flow revised 28-Nov-2026).

Stages of a requisition (requisition_issue.tasks):

  APPROVAL  raised by anyone signed in who is not view-only; approved within
            1 working day by SCAFF_APPROVERS (Gourab Chakraborty, Sonu Kumar Yadav)
  ISSUE     issued within 1 working day of the approval, by SCAFF_APPROVERS
            (part issues allowed, or 'issue complete')
  RECEIVE   material back, by SCAFF_APPROVERS, within 1 working day from the
            later of the issue and the date of return; it goes into Merge Stock
  MERGE     Merge Stock -> Repair / Painting / Scrap, the rest OK; finished
            Repair and Painting are OK too - approved by SCAFF_SORTERS (Sonu)
  GOOD      OK qty waits for SCAFF_GOOD_APPROVERS (Gourab) to merge it into
            Good Stock, or send it back to Merge Stock (owner 10-Dec-2026)
  DONE      everything issued is back, sorted and approved into Good Stock
  REJECTED  not approved

  1 working day = 8.5 working hours (10:00-18:30; Sundays, holidays skipped).

Quantities on a row (existing columns, no schema change):
  step4_RECEIVED_QTY  received in total        merge_stock       still unsorted
  repair_required     in repair                painting_required in painting
  scrap_material      scrapped                 merge_status      OK, awaiting
                                                                 Gourab's approval
  Good Stock = received - merge - repair - painting - scrap - awaiting approval

Stock of a material (Stock tab; Available Qty on the New Scaffolding form) =
  the stock counted on the opening date (requisition_issue.material_stock_opening,
  as_of) - qty issued on requisitions raised since + Good Stock back on them.
  SCAFF_APPROVERS update a count there (as_of becomes that day).

Rows from the old table (current_stage 'NEW') keep their old meaning of
merge_stock; their stage is worked out from their numbers (derive_stage).
"""
from datetime import datetime, timedelta, time as dtime

from flask import Blueprint, jsonify, redirect, render_template, request, session, url_for, flash

bp = Blueprint("scaffolding_stages", __name__)
D = {}                       # set by init(): mysql, DictCursor, view_only(emp)

T = "requisition_issue.tasks"
TAT_HOURS = 8.5
DAY_START, DAY_END = dtime(10, 0), dtime(18, 30)

# Approve, Issue, Receive and Merge-stock rights (owner 27/28-Nov-2026).
SCAFF_APPROVERS = {
    "AR001635",              # Gourab Chakraborty
    "AR000345",              # Sonu Kumar Yadav
    "AR002251",              # Tathagata Sengupta - master access, 08-Dec-2026
}

# After receipt (owner 10-Dec-2026): Sonu approves the Repair / Painting / Scrap
# split of Merge Stock, then Gourab approves the final merge into Good Stock.
# AR002251 keeps master access to both.
SCAFF_SORTERS = {"AR000345", "AR002251"}          # Sonu Kumar Yadav
SCAFF_GOOD_APPROVERS = {"AR001635", "AR002251"}   # Gourab Chakraborty

STAGES = [("APPROVAL", "Pending Approval"), ("ISSUE", "Pending Issue"),
          ("RECEIVE", "Pending Receive"), ("MERGE", "Merge Stock / Repair / Painting"),
          ("GOOD", "Pending Good Stock Approval"),
          ("DONE", "Completed"), ("REJECTED", "Rejected")]
NEW_STAGES = {"APPROVAL", "ISSUE", "RECEIVE", "MERGE", "GOOD", "DONE", "REJECTED"}
PARTS = ("merge_stock", "repair_required", "painting_required", "scrap_material", "merge_status")
UOMS = ["Nos", "Piece", "SET", "PAIR", "KG", "TON", "MTR", "CM", "MM", "RMT", "SQM", "LTR",
        "ROLL", "BUNDLE", "PACK", "DOZEN"]


def init(app, mysql, DictCursor, view_only=lambda emp: False, s3_upload=None, s3_download=None, s3_enabled=None):
    D.update(mysql=mysql, DictCursor=DictCursor, view_only=view_only,
             s3_up=s3_upload, s3_down=s3_download, s3_enabled=s3_enabled or (lambda: False))
    app.register_blueprint(bp)


# ── helpers ────────────────────────────────────────────────────────────────
def _cur():
    return D["mysql"].connection.cursor(D["DictCursor"])


def _me():
    return str(session.get("emp_code") or session.get("emp_id") or "").strip().upper()


def _holidays(cur):
    try:
        cur.execute("SELECT holiday_date FROM requisition_issue.holidays")
        return {r["holiday_date"] for r in cur.fetchall()}
    except Exception:        # noqa: BLE001
        return set()


def _working(d, holidays):
    return d.weekday() != 6 and d not in holidays


def add_work_hours(start, hours, holidays):
    """Pure: `start` + `hours` of working time (10:00-18:30, no Sundays / holidays)."""
    t = start.replace(second=0, microsecond=0)
    left = timedelta(hours=hours)
    while True:
        day = t.date()
        if not _working(day, holidays):
            t = datetime.combine(day + timedelta(days=1), DAY_START)
            continue
        if t.time() < DAY_START:
            t = datetime.combine(day, DAY_START)
        end = datetime.combine(day, DAY_END)
        if t >= end:
            t = datetime.combine(day + timedelta(days=1), DAY_START)
            continue
        if t + left <= end:
            return t + left
        left -= end - t
        t = datetime.combine(day + timedelta(days=1), DAY_START)


def receive_start(issue_done, return_date):
    """The receive clock starts at the later of the issue and 10:00 on the date of return."""
    rd = None
    if return_date:
        try:
            rd = datetime.combine(return_date if not isinstance(return_date, str)
                                  else datetime.strptime(return_date[:10], "%Y-%m-%d").date(), DAY_START)
        except Exception:    # noqa: BLE001
            rd = None
    return max(issue_done, rd) if rd else issue_done


def _qty(v):
    """A quantity from requisition_issue.tasks as an int. Several of its qty
    columns are VARCHAR (step4_RECEIVED_QTY, merge_stock, repair_required,
    painting_required, scrap_material, quantity), so values come back as text
    ('2', '2.0', '', None); arithmetic on them crashed the dashboard
    (30-Nov-2026: TypeError int - str in stock_rows after the first
    requisitions of a stocked material)."""
    if v is None:
        return 0
    try:
        return int(round(float(str(v).strip() or 0)))
    except (TypeError, ValueError):
        return 0


def good_stock(r):
    """Pure: Good Stock of a (new-flow) row = received - merge - repair - painting
    - scrap - OK qty still awaiting Gourab's approval (merge_status)."""
    g = sum(-_qty(r.get(k)) for k in PARTS)
    return max(0, _qty(r.get("step4_RECEIVED_QTY")) + g)


def flow_stage(r):
    """Pure: the stage of a new-flow row after receipt from its quantities."""
    iss, rec = _qty(r.get("issue_qty")), _qty(r.get("step4_RECEIVED_QTY"))
    if rec < iss:
        return "RECEIVE"
    if sum(_qty(r.get(k)) for k in ("merge_stock", "repair_required", "painting_required")) > 0:
        return "MERGE"
    if _qty(r.get("merge_status")) > 0:
        return "GOOD"
    return "DONE"


def available_qty(cur, material):
    """Stock counted on the opening date (requisition_issue.material_stock_opening,
    as_of) - qty issued on requisitions raised from that date + Good Stock
    received back on them. Without an opening row: issued / good of all time."""
    m = str(material or "").strip()
    opening, as_of = 0, None
    try:
        cur.execute("SELECT opening_qty, as_of FROM requisition_issue.material_stock_opening WHERE TRIM(materials_name)=%s", (m,))
        r = cur.fetchone() or {}
        opening, as_of = _qty(r.get("opening_qty")), r.get("as_of")
    except Exception:        # noqa: BLE001  (table not created)
        pass
    sql = f"""SELECT COALESCE(SUM(IFNULL(issue_qty,0)),0) AS issued,
                     COALESCE(SUM(GREATEST(0, IFNULL(step4_RECEIVED_QTY,0) - IFNULL(merge_stock,0) - IFNULL(repair_required,0)
                                           - IFNULL(painting_required,0) - IFNULL(scrap_material,0)
                                           - IFNULL(NULLIF(merge_status,''),0))),0) AS good
                FROM {T} WHERE is_view = 1 AND TRIM(materials_name)=%s"""
    args = [m]
    if as_of:
        sql += " AND created_at >= %s"
        args.append(as_of)
    cur.execute(sql, args)
    r = cur.fetchone() or {}
    return opening - _qty(r.get("issued")) + _qty(r.get("good"))


def _status(planned, done, now):
    if not planned:
        return "", ""
    ref = done or now
    late_h = (ref - planned).total_seconds() / 3600
    if done:
        return ("On time", "ok") if late_h <= 0 else (f"Late {late_h:.1f} h", "late")
    return (f"Due in {-late_h:.1f} h", "due") if late_h <= 0 else (f"Delayed {late_h:.1f} h", "late")


def _history(old, qty, now):
    entry = f"{now.strftime('%d-%m-%Y %H:%M:%S')} ({qty})"
    return (str(old).rstrip() + "\n" + entry) if old and str(old).strip() else entry


def schema_ready():
    """No schema change is needed any more (owner 27-Nov-2026: 'without query'):
    the stage system uses only the columns requisition_issue.tasks already has."""
    return True


def _last_time(history):
    """Time of the last 'dd-mm-YYYY HH:MM:SS (qty)' line of an issue / receive history."""
    for line in reversed(str(history or "").strip().splitlines()):
        try:
            return datetime.strptime(line.split("(")[0].strip(), "%d-%m-%Y %H:%M:%S")
        except ValueError:
            continue
    return None


def derive_stage(r):
    """The row's stage: current_stage when it holds one of ours, else from its numbers."""
    st = (r.get("current_stage") or "").strip().upper()
    if st in ("RECEIVE", "MERGE", "GOOD", "DONE"):
        return flow_stage(r)
    if st in NEW_STAGES:
        return st
    if (r.get("status") or "").strip().lower() == "rejected":
        return "REJECTED"
    q, iss, rec = (_qty(r.get(k)) for k in ("quantity", "issue_qty", "step4_RECEIVED_QTY"))
    # old rows issued without an approver (the old table allowed it) are past approval
    if not (r.get("approved_by_emp_code") or "").strip() and iss == 0 and rec == 0:
        return "APPROVAL"
    if iss < q and rec == 0:
        return "ISSUE"
    if rec < iss:
        return "RECEIVE"
    return "DONE"


def _stock_materials():
    """The New Scaffolding dropdown: only materials with a stock figure (owner
    28-Nov-2026: 'only new' - the 39 items counted on 24-Nov-2026), in the
    A-Z order; old names stay on old requisitions only."""
    try:
        c = _cur()
        c.execute("SELECT materials_name FROM requisition_issue.material_stock_opening ORDER BY materials_name")
        names = [r["materials_name"] for r in c.fetchall()]
        c.close()
        return names
    except Exception:        # noqa: BLE001
        return []


def stock_rows(cur):
    """Every material with a stock count: counted, issued since, out on site, in
    merge / repair / painting, scrapped, good back and available now."""
    try:
        cur.execute("SELECT materials_name, opening_qty, as_of FROM requisition_issue.material_stock_opening ORDER BY materials_name")
        base = cur.fetchall()
    except Exception:        # noqa: BLE001
        return []
    cur.execute(f"""SELECT TRIM(materials_name) AS m, created_at, IFNULL(issue_qty,0) AS iss, IFNULL(step4_RECEIVED_QTY,0) AS rec,
                           IFNULL(merge_stock,0) AS mrg, IFNULL(repair_required,0) AS rep, IFNULL(painting_required,0) AS pai,
                           IFNULL(scrap_material,0) AS scr, IFNULL(merge_status,0) AS okq, current_stage
                      FROM {T} WHERE is_view = 1""")
    tasks = cur.fetchall()
    out = []
    for b in base:
        m, as_of = b["materials_name"].strip(), b.get("as_of")
        x = dict(materials_name=m, counted=_qty(b["opening_qty"]), as_of=as_of,
                 issued=0, on_site=0, merge=0, repair=0, painting=0, scrap=0, awaiting=0, good=0)
        for t in tasks:
            if t["m"] != m or (as_of and t["created_at"] and t["created_at"].date() < as_of):
                continue
            iss, rec, mrg, rep, pai, scr, okq = (_qty(t[k]) for k in ("iss", "rec", "mrg", "rep", "pai", "scr", "okq"))
            x["issued"] += iss
            x["on_site"] += max(0, iss - rec)
            x["merge"] += mrg
            x["repair"] += rep
            x["painting"] += pai
            x["scrap"] += scr
            x["awaiting"] += okq
            x["good"] += max(0, rec - mrg - rep - pai - scr - okq)
        x["available"] = x["counted"] - x["issued"] + x["good"]
        out.append(x)
    photos = _stock_photos(cur)
    for x in out:
        ph = photos.get(x["materials_name"].upper(), [])
        x["photo_id"] = ph[0]["id"] if ph else None
        x["photo_at"] = ph[0]["uploaded_at"] if ph else None
        x["photo_n"] = len(ph)
    return out


# ── stock photos ─────────────────────────────────────────────────────────
#    04-Dec-2026: photos of a material, shown in the Stock tab.
#    08-Dec-2026 (owner): "In Scaffolding, show the photo only, no upload need.
#    In Issue and Receive photo upload is mandatory." The Stock tab only shows
#    photos now; each Issue and each Receive must carry a photo, stored here
#    with its task_id and stage (ISSUE / RECEIVE) under the task's material.
#    One row per photo in requisition_issue.material_stock_photo; the image in S3
#    under uploads/scaffolding_stock/. The newest photo of a material is shown.
PHOTO_TABLE = "requisition_issue.material_stock_photo"
PHOTO_DIR = "uploads/scaffolding_stock"
MAX_PHOTO = 15 * 1024 * 1024
PHOTO_TYPES = {b"\xff\xd8\xff": ("jpg", "image/jpeg"), b"\x89PNG": ("png", "image/png"),
               b"RIFF": ("webp", "image/webp")}


def _ensure_photo_table(cur):
    cur.execute(f"""CREATE TABLE IF NOT EXISTS {PHOTO_TABLE} (
        id INT AUTO_INCREMENT PRIMARY KEY,
        materials_name VARCHAR(255) NOT NULL,
        s3_path VARCHAR(255) NOT NULL,
        content_type VARCHAR(40) NOT NULL,
        size INT NOT NULL,
        uploaded_by VARCHAR(20) NOT NULL,
        uploaded_at DATETIME NOT NULL,
        task_id INT NULL,
        stage VARCHAR(20) NULL,
        KEY ix_mat (materials_name, uploaded_at),
        KEY ix_task (task_id))""")


def _stock_photos(cur):
    """{MATERIAL (upper): [photo rows, newest first]}; {} until the first upload."""
    try:
        cur.execute(f"SELECT id, materials_name, uploaded_at, task_id, stage FROM {PHOTO_TABLE} ORDER BY uploaded_at DESC, id DESC")
        rows = cur.fetchall()
    except Exception:        # noqa: BLE001  (table not created yet)
        return {}
    out = {}
    for r in rows:
        out.setdefault(str(r["materials_name"]).strip().upper(), []).append(r)
    return out


def _photo_kind(data):
    for magic, kind in PHOTO_TYPES.items():
        if data.startswith(magic) and (magic != b"RIFF" or data[8:12] == b"WEBP"):
            return kind
    return None


def _read_photo(f):
    """Check one uploaded photo -> (data, kind, None) or (None, None, error text)."""
    if not f or not f.filename:
        return None, None, "Take or attach a photo - it is mandatory."
    data = f.read(MAX_PHOTO + 1)
    if len(data) > MAX_PHOTO:
        return None, None, "The photo is too large (15 MB at most)."
    kind = _photo_kind(data)
    if not kind:
        return None, None, "Upload a JPG, PNG or WEBP photo."
    if not D["s3_enabled"]() or not D.get("s3_up"):
        return None, None, "File storage (S3) is not configured on this server."
    return data, kind, None


def _store_photo(cur, material, data, kind, me, task_id=None, stage=None):
    import secrets
    path = f"{PHOTO_DIR}/{secrets.token_hex(12)}.{kind[0]}"
    D["s3_up"](path, data, kind[1])
    _ensure_photo_table(cur)
    cur.execute(f"""INSERT INTO {PHOTO_TABLE} (materials_name, s3_path, content_type, size, uploaded_by, uploaded_at, task_id, stage)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (material, path, kind[1], len(data), me, datetime.now(), task_id, stage))


def _task_photos(cur):
    """{task_id: number of Issue / Receive photos}."""
    try:
        cur.execute(f"SELECT task_id, COUNT(*) AS n FROM {PHOTO_TABLE} WHERE task_id IS NOT NULL GROUP BY task_id")
        return {r["task_id"]: r["n"] for r in cur.fetchall()}
    except Exception:        # noqa: BLE001  (table not created yet)
        return {}


# ── dashboard ─────────────────────────────────────────────────────────────
@bp.route("/scaffolding")
def dashboard():
    if not _me():
        return redirect(url_for("login"))
    me = _me()
    cur = _cur()
    cur.execute(f"""SELECT t.*, alcovedb_2024.emp_name(t.hod_emp_code) AS hod_name,
                           alcovedb_2024.emp_name(t.created_emp_id) AS raised_by,
                           alcovedb_2024.emp_name(t.approved_by_emp_code) AS approved_by_name
                      FROM {T} t WHERE t.is_view = 1 ORDER BY t.task_id DESC""")
    rows = cur.fetchall()
    cur.execute("SELECT * FROM requisition_issue.dropdown_master")
    dd = cur.fetchall()
    cur.close()
    now = datetime.now()
    cur = _cur()
    hol = _holidays(cur)
    stock = stock_rows(cur)
    tphotos = _task_photos(cur)
    cur.close()
    avail = {x["materials_name"]: x["available"] for x in stock}
    counts = {k: 0 for k, _ in STAGES}
    for r in rows:
        # several qty columns are VARCHAR: hand the page numbers, never text
        # (30-Nov-2026: the All / Merge tabs crashed adding merge + repair + painting)
        for k in ("quantity", "issue_qty", "step4_RECEIVED_QTY", "merge_stock", "repair_required",
                  "painting_required", "scrap_material", "merge_status"):
            if k in r and r[k] is not None:
                r[k] = _qty(r[k])
        st = derive_stage(r)
        r["stage"] = st
        issued, rec = _qty(r.get("issue_qty")), _qty(r.get("step4_RECEIVED_QTY"))
        r["issued"], r["received"] = issued, rec
        r["to_issue"] = max(0, _qty(r.get("quantity")) - issued)
        r["to_receive"] = max(0, issued - rec)
        legacy = (r.get("current_stage") or "").strip().upper() not in NEW_STAGES
        r["legacy"] = legacy
        r["good_stock"] = (max(0, rec - _qty(r.get("scrap_material"))) if legacy else good_stock(r)) if rec else None
        r["awaiting"] = 0 if legacy else _qty(r.get("merge_status"))
        r["in_merge"] = (not legacy) and sum(_qty(r.get(k)) for k in ("merge_stock", "repair_required", "painting_required")) > 0
        r["available_now"] = avail.get((r.get("materials_name") or "").strip())
        r["photo_n"] = tphotos.get(r.get("task_id"), 0)
        r["reject_remark"] = r.get("step3_remarks") if st == "REJECTED" else None
        r["planned"], r["status_txt"], r["status_cls"] = None, "", ""
        try:
            if st == "APPROVAL" and r.get("created_at"):
                r["planned"] = add_work_hours(r["created_at"], TAT_HOURS, hol)
                r["status_txt"], r["status_cls"] = _status(r["planned"], None, now)
            elif st == "ISSUE" and r.get("step3_timestamp"):
                r["planned"] = add_work_hours(r["step3_timestamp"], TAT_HOURS, hol)
                r["status_txt"], r["status_cls"] = _status(r["planned"], None, now)
            elif st in ("RECEIVE", "DONE"):
                issued_at = _last_time(r.get("step2_timestamp"))
                if issued_at:
                    r["planned"] = add_work_hours(receive_start(issued_at, r.get("date_of_return_of_materials")), TAT_HOURS, hol)
                    done_at = _last_time(r.get("step4_RECEIVED_DATE")) if st == "DONE" else None
                    if st == "RECEIVE" or done_at:
                        r["status_txt"], r["status_cls"] = _status(r["planned"], done_at, now)
        except Exception:    # noqa: BLE001
            pass
    # Merge and Good-approval work can sit on a row that is still part-received
    # (or still has Repair open), so those two tabs go by quantities.
    for r in rows:
        for k, _ in STAGES:
            if (r["in_merge"] if k == "MERGE" else r["awaiting"] > 0 if k == "GOOD" else r["stage"] == k):
                counts[k] += 1
    view_only = bool(D["view_only"](me))
    lists = {"issue_to": sorted({x["issue_to"] for x in dd if x.get("issue_to")}),
             "department": sorted({x["department"] for x in dd if x.get("department")}),
             "location": sorted({x["location_of_use"] for x in dd if x.get("location_of_use")}),
             "material": _stock_materials() or sorted({x["materials_name"] for x in dd if x.get("materials_name")}),
             "hod": []}
    units = list(UOMS)
    for x in dd:
        for u in str(x.get("unit") or "").split(","):
            if u.strip() and u.strip() not in units:
                units.append(u.strip())
    # HOD list = the current active HODs (owner 28-Nov-2026): an ACTIVE employee
    # who is the HOD of at least one ACTIVE employee in employee_master
    cur = _cur()
    cur.execute("""SELECT DISTINCT TRIM(h.Emp_Code) AS c, TRIM(h.Person_Accountable) AS n
                     FROM alcovedb_2024.employee_master e
                     JOIN alcovedb_2024.employee_master h
                       ON h.Emp_Code = TRIM(e.HOD_ID) COLLATE utf8mb4_general_ci
                    WHERE e.STATUS = 'ACTIVE' AND h.STATUS = 'ACTIVE'
                    ORDER BY n""")
    hods = cur.fetchall()
    cur.close()
    lists["hod"] = [r["c"] for r in hods]
    hod_names = {r["c"]: r["n"] for r in hods}
    tab = (request.args.get("stage") or "APPROVAL").upper()
    if tab not in counts and tab not in ("ALL", "STOCK", "HISTORY"):
        tab = "APPROVAL"
    is_appr = me in SCAFF_APPROVERS
    return render_template("scaffolding_stages.html", rows=rows, counts=counts, stages=STAGES, tab=tab,
                           is_approver=is_appr, can_create=not view_only, can_issue=is_appr,
                           can_sort=me in SCAFF_SORTERS, can_good=me in SCAFF_GOOD_APPROVERS,
                           lists=lists, units=units, hod_names=hod_names, tat=TAT_HOURS, stock=stock)


@bp.route("/scaffolding/available")
def available():
    if not _me():
        return jsonify(error="signed out"), 401
    cur = _cur()
    try:
        q = available_qty(cur, request.args.get("material"))
    finally:
        cur.close()
    return jsonify(material=request.args.get("material"), available=q)


# ── create (same users as before: anyone signed in who is not view-only) ──
@bp.route("/scaffolding/create", methods=["POST"])
def create():
    me = _me()
    if not me:
        return redirect(url_for("login"))
    if D["view_only"](me):
        flash("View-only users cannot raise a scaffolding requisition.", "danger")
        return redirect(url_for(".dashboard"))
    f = request.form
    mats, qtys, uoms = f.getlist("materials_name[]"), f.getlist("required_qty[]"), f.getlist("unit[]")
    if not mats:
        flash("Add at least one material.", "danger")
        return redirect(url_for(".dashboard"))
    now = datetime.now()
    cur = _cur()
    try:
        planned = add_work_hours(now, TAT_HOURS, _holidays(cur))
        made = []
        for i, m in enumerate(mats):
            m = (m or "").strip()
            try:
                q = int(float(qtys[i]))
            except (ValueError, IndexError):
                q = 0
            if not m or q <= 0:
                continue
            cur.execute(f"""INSERT INTO {T}
                (issue_to, department, hod_emp_code, location_of_use, date_of_return_of_materials,
                 materials_name, quantity, unit, current_stage, status,
                 emp_id, created_at, created_emp_id, planned_end_time, is_view)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'APPROVAL','Submitted',%s,%s,%s,%s,1)""",
                        (f.get("issue_to"), f.get("department"), (f.get("hod_emp_code") or "").strip() or None,
                         f.get("location_of_use"), f.get("date_of_return_of_materials") or None,
                         m, q, uoms[i] if i < len(uoms) else None,
                         me, now, me, planned))
            made.append(cur.lastrowid)
        D["mysql"].connection.commit()
    except Exception as e:   # noqa: BLE001
        D["mysql"].connection.rollback()
        flash(f"Could not raise the requisition: {e}", "danger")
        return redirect(url_for(".dashboard"))
    finally:
        cur.close()
    flash(f"Requisition raised: #{', #'.join(map(str, made))} - pending approval.", "success")
    return redirect(url_for(".dashboard"))


def _load(cur, tid):
    cur.execute(f"SELECT * FROM {T} WHERE is_view = 1 AND task_id = %s FOR UPDATE", (tid,))
    return cur.fetchone()


def _log(cur, tid, frm, to, remark, now):
    try:
        cur.execute("""INSERT INTO requisition_issue.task_updates (task_id, from_stage, to_stage, remark, emp_id, actual_time)
                       VALUES (%s,%s,%s,%s,%s,%s)""", (tid, frm, to, (remark or "")[:500], _me(), now))
    except Exception:        # noqa: BLE001
        pass


# ── approval (only SCAFF_APPROVERS, 1 working day) ───────────────────────
@bp.route("/scaffolding/<int:tid>/approve", methods=["POST"])
def approve(tid):
    me = _me()
    if me not in SCAFF_APPROVERS:
        flash("Only the scaffolding approvers can approve.", "danger")
        return redirect(url_for(".dashboard"))
    decision = request.form.get("decision")
    remark = (request.form.get("remark") or "").strip()
    now = datetime.now()
    cur = _cur()
    try:
        t = _load(cur, tid)
        if not t or derive_stage(t) != "APPROVAL":
            flash("This requisition is not pending approval.", "warning")
            return redirect(url_for(".dashboard"))
        if decision == "reject":
            cur.execute(f"""UPDATE {T} SET current_stage='REJECTED', status='Rejected', step3_CHECKED_STATUS='Rejected',
                            step3_remarks=%s, step3_timestamp=%s, approved_by_emp_code=%s WHERE task_id=%s""",
                        (remark, now, me, tid))
            _log(cur, tid, "APPROVAL", "REJECTED", remark, now)
            msg = f"#{tid} rejected."
        else:
            cur.execute(f"""UPDATE {T} SET current_stage='ISSUE', status='Approved', approved_by_emp_code=%s,
                            step3_CHECKED_STATUS='Approved', step3_timestamp=%s, step3_remarks=%s WHERE task_id=%s""",
                        (me, now, remark or None, tid))
            _log(cur, tid, "APPROVAL", "ISSUE", remark, now)
            msg = f"#{tid} approved - pending issue."
        D["mysql"].connection.commit()
    finally:
        cur.close()
    flash(msg, "success")
    return redirect(url_for(".dashboard", stage="APPROVAL"))


# ── issue (only SCAFF_APPROVERS, 1 working day from the approval) ────────
@bp.route("/scaffolding/<int:tid>/issue", methods=["POST"])
def issue(tid):
    me = _me()
    if me not in SCAFF_APPROVERS:
        flash("Only Gourab Chakraborty / Sonu Kumar Yadav can issue scaffolding.", "danger")
        return redirect(url_for(".dashboard"))
    try:
        qty = int(float(request.form.get("issue_qty") or 0))
    except ValueError:
        qty = 0
    complete = request.form.get("complete") == "1"
    remark = (request.form.get("remark") or "").strip()
    data, kind, perr = _read_photo(request.files.get("photo"))
    if perr:
        flash(f"#{tid} not issued: {perr}", "danger")
        return redirect(url_for(".dashboard", stage="ISSUE"))
    now = datetime.now()
    cur = _cur()
    try:
        t = _load(cur, tid)
        if not t or derive_stage(t) != "ISSUE":
            flash("This requisition is not pending issue.", "warning")
            return redirect(url_for(".dashboard"))
        issued = _qty(t.get("issue_qty"))
        total = _qty(t.get("quantity"))
        if qty < 0 or issued + qty > total:
            flash(f"Issue qty must be between 0 and {total - issued}.", "danger")
            return redirect(url_for(".dashboard", stage="ISSUE"))
        if qty == 0 and not (complete and issued > 0):
            flash("Enter the qty issued.", "danger")
            return redirect(url_for(".dashboard", stage="ISSUE"))
        new_issued = issued + qty
        hist = _history(t.get("step2_timestamp"), qty, now) if qty else t.get("step2_timestamp")
        done = new_issued >= total or complete
        if done:
            if not qty:      # 'issue complete' with nothing more: stamp the completion time
                hist = _history(t.get("step2_timestamp"), 0, now)
            cur.execute(f"""UPDATE {T} SET issue_qty=%s, step2_remarks=%s, step2_timestamp=%s, current_stage='RECEIVE',
                            status='Issued' WHERE task_id=%s""",
                        (new_issued, remark or t.get("step2_remarks"), hist, tid))
            _log(cur, tid, "ISSUE", "RECEIVE", remark, now)
        else:
            cur.execute(f"UPDATE {T} SET issue_qty=%s, step2_remarks=%s, step2_timestamp=%s WHERE task_id=%s",
                        (new_issued, remark or t.get("step2_remarks"), hist, tid))
        _store_photo(cur, (t.get("materials_name") or "").strip(), data, kind, me, tid, "ISSUE")
        D["mysql"].connection.commit()
    finally:
        cur.close()
    flash(f"#{tid}: {qty} issued" + (" - pending receive." if done else f" ({total - new_issued} still to issue)."), "success")
    return redirect(url_for(".dashboard", stage="ISSUE"))


# ── receive (only SCAFF_APPROVERS, 1 working day) -> Merge Stock ──────────
def _set_flow(cur, tid, row):
    st = flow_stage(row)
    cur.execute(f"UPDATE {T} SET current_stage=%s, status=%s WHERE task_id=%s",
                (st, {"RECEIVE": "Part received", "MERGE": "In merge stock",
                      "GOOD": "Awaiting Good Stock approval", "DONE": "Completed"}[st], tid))
    return st


def _num(f, k):
    try:
        return max(0, int(float(f.get(k) or 0)))
    except ValueError:
        return 0


@bp.route("/scaffolding/<int:tid>/receive", methods=["POST"])
def receive(tid):
    me = _me()
    if me not in SCAFF_APPROVERS:
        flash("Only Gourab Chakraborty / Sonu Kumar Yadav can receive.", "danger")
        return redirect(url_for(".dashboard"))
    rec = _num(request.form, "received_qty")
    remark = (request.form.get("remark") or "").strip()
    data, kind, perr = _read_photo(request.files.get("photo"))
    if perr:
        flash(f"#{tid} not received: {perr}", "danger")
        return redirect(url_for(".dashboard", stage="RECEIVE"))
    now = datetime.now()
    cur = _cur()
    try:
        t = _load(cur, tid)
        if not t or derive_stage(t) != "RECEIVE":
            flash("This requisition is not pending receive.", "warning")
            return redirect(url_for(".dashboard"))
        issued, old = _qty(t.get("issue_qty")), _qty(t.get("step4_RECEIVED_QTY"))
        if rec <= 0 or old + rec > issued:
            flash(f"Received qty must be between 1 and {issued - old}.", "danger")
            return redirect(url_for(".dashboard", stage="RECEIVE"))
        legacy = (t.get("current_stage") or "").strip().upper() not in NEW_STAGES
        merge = (0 if legacy else _qty(t.get("merge_stock"))) + rec
        cur.execute(f"""UPDATE {T} SET step4_RECEIVED_QTY=%s, step4_RECEIVED_DATE=%s, step4_remarks=%s, merge_stock=%s
                        WHERE task_id=%s""",
                    (old + rec, _history(t.get("step4_RECEIVED_DATE"), rec, now), remark or t.get("step4_remarks"), merge, tid))
        row = dict(t, step4_RECEIVED_QTY=old + rec, merge_stock=merge)
        if legacy:
            row.update(repair_required=0, painting_required=0, merge_status=0)
        st = _set_flow(cur, tid, row)
        _store_photo(cur, (t.get("materials_name") or "").strip(), data, kind, me, tid, "RECEIVE")
        _log(cur, tid, "RECEIVE", st, f"received {rec} into merge stock {remark}".strip(), now)
        D["mysql"].connection.commit()
    finally:
        cur.close()
    flash(f"#{tid}: {rec} received into Merge Stock.", "success")
    return redirect(url_for(".dashboard", stage="MERGE"))


# ── Sonu: Merge Stock -> Repair / Painting / Scrap / OK; Repair, Painting done -> OK
#    OK qty (merge_status) then waits for Gourab's Good Stock approval.
@bp.route("/scaffolding/<int:tid>/process", methods=["POST"])
def process(tid):
    me = _me()
    if me not in SCAFF_SORTERS:
        flash("Only Sonu Kumar Yadav approves the Repair / Painting / Scrap split of Merge Stock.", "danger")
        return redirect(url_for(".dashboard", stage="MERGE"))
    f = request.form
    to_rep, to_pai, to_good, to_scr = (_num(f, k) for k in ("to_repair", "to_painting", "to_good", "to_scrap"))
    rep_done, pai_done = _num(f, "repair_done"), _num(f, "painting_done")
    remark = (f.get("remark") or "").strip()
    now = datetime.now()
    cur = _cur()
    try:
        t = _load(cur, tid)
        if not t or (t.get("current_stage") or "").strip().upper() not in NEW_STAGES:
            flash("This requisition is not in the merge stock flow.", "warning")
            return redirect(url_for(".dashboard"))
        M, Rp, Pt, S, OK = (_qty(t.get(k)) for k in PARTS)
        if to_rep + to_pai + to_good + to_scr > M:
            flash(f"Only {M} in Merge Stock to sort.", "danger")
            return redirect(url_for(".dashboard", stage="MERGE"))
        if rep_done > Rp + to_rep or pai_done > Pt + to_pai:
            flash("Finished qty cannot exceed what is in Repair / Painting.", "danger")
            return redirect(url_for(".dashboard", stage="MERGE"))
        if not any((to_rep, to_pai, to_good, to_scr, rep_done, pai_done)):
            flash("Enter at least one qty.", "danger")
            return redirect(url_for(".dashboard", stage="MERGE"))
        M2 = M - to_rep - to_pai - to_good - to_scr
        Rp2, Pt2, S2 = Rp + to_rep - rep_done, Pt + to_pai - pai_done, S + to_scr
        OK2 = OK + to_good + rep_done + pai_done
        cur.execute(f"""UPDATE {T} SET merge_stock=%s, repair_required=%s, painting_required=%s, scrap_material=%s,
                        merge_status=%s,
                        repair_timestamp=IF(%s>0,%s,repair_timestamp), painting_timestamp=IF(%s>0,%s,painting_timestamp),
                        scrap_timestamp=IF(%s>0,%s,scrap_timestamp) WHERE task_id=%s""",
                    (M2, Rp2, Pt2, S2, OK2, to_rep + rep_done, now, to_pai + pai_done, now, to_scr, now, tid))
        row = dict(t, merge_stock=M2, repair_required=Rp2, painting_required=Pt2, scrap_material=S2, merge_status=OK2)
        st = _set_flow(cur, tid, row)
        _log(cur, tid, "MERGE", st, (f"Sonu approved: merge -> repair {to_rep}, painting {to_pai}, scrap {to_scr}, "
                                      f"OK {to_good}; repair done {rep_done}, painting done {pai_done} "
                                      f"(awaiting Good Stock approval {OK2}) {remark}").strip(), now)
        D["mysql"].connection.commit()
    finally:
        cur.close()
    flash(f"#{tid} updated - {OK2} awaiting Gourab Chakraborty's Good Stock approval.", "success")
    return redirect(url_for(".dashboard", stage="MERGE"))


# ── Gourab: OK qty -> Good Stock (or back to Merge Stock for re-sorting) ──
@bp.route("/scaffolding/<int:tid>/good", methods=["POST"])
def approve_good(tid):
    me = _me()
    if me not in SCAFF_GOOD_APPROVERS:
        flash("Only Gourab Chakraborty approves the final merge into Good Stock.", "danger")
        return redirect(url_for(".dashboard", stage="GOOD"))
    f = request.form
    ok_qty, back = _num(f, "approve_qty"), _num(f, "back_qty")
    now = datetime.now()
    cur = _cur()
    try:
        t = _load(cur, tid)
        if not t or (t.get("current_stage") or "").strip().upper() not in NEW_STAGES:
            flash("This requisition is not in the merge stock flow.", "warning")
            return redirect(url_for(".dashboard", stage="GOOD"))
        OK, M = _qty(t.get("merge_status")), _qty(t.get("merge_stock"))
        if not ok_qty and not back:
            flash("Enter the qty to approve into Good Stock (or to send back).", "danger")
            return redirect(url_for(".dashboard", stage="GOOD"))
        if ok_qty + back > OK:
            flash(f"Only {OK} awaiting Good Stock approval.", "danger")
            return redirect(url_for(".dashboard", stage="GOOD"))
        OK2, M2 = OK - ok_qty - back, M + back
        cur.execute(f"""UPDATE {T} SET merge_status=%s, merge_stock=%s, merge_timestamp=IF(%s>0,%s,merge_timestamp)
                        WHERE task_id=%s""", (OK2, M2, ok_qty, now, tid))
        row = dict(t, merge_status=OK2, merge_stock=M2)
        st = _set_flow(cur, tid, row)
        _log(cur, tid, "GOOD", st, f"Gourab approved {ok_qty} into Good Stock; {back} sent back to Merge Stock", now)
        D["mysql"].connection.commit()
    finally:
        cur.close()
    msg = f"#{tid}: {ok_qty} merged into Good Stock (now {good_stock(row)})"
    if back:
        msg += f", {back} sent back to Merge Stock"
    flash(msg + (" - completed." if st == "DONE" else "."), "success")
    return redirect(url_for(".dashboard", stage="GOOD"))


# ── stock count update (SCAFF_APPROVERS): a new count starts a new period ─
@bp.route("/scaffolding/stock", methods=["POST"])
def stock_update():
    me = _me()
    if me not in SCAFF_APPROVERS:
        flash("Only Gourab Chakraborty / Sonu Kumar Yadav can update the stock.", "danger")
        return redirect(url_for(".dashboard", stage="STOCK"))
    m = (request.form.get("materials_name") or "").strip()[:255]
    try:
        q = int(float(request.form.get("qty") or ""))
    except ValueError:
        q = -1
    if not m or q < 0:
        flash("Give the material and its counted qty.", "danger")
        return redirect(url_for(".dashboard", stage="STOCK"))
    today = datetime.now().date()
    cur = _cur()
    try:
        cur.execute("""INSERT INTO requisition_issue.material_stock_opening (materials_name, opening_qty, as_of, updated_by)
                       VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE opening_qty=VALUES(opening_qty), as_of=VALUES(as_of),
                       updated_by=VALUES(updated_by)""", (m, q, today, me))
        D["mysql"].connection.commit()
    finally:
        cur.close()
    flash(f"Stock of {m} set to {q} as counted on {today.strftime('%d %b %Y')}.", "success")
    return redirect(url_for(".dashboard", stage="STOCK"))


@bp.route("/scaffolding/stock/photo/<int:pid>")
def stock_photo(pid):
    from flask import Response, abort
    if not _me():
        return redirect(url_for("login"))
    cur = _cur()
    try:
        cur.execute(f"SELECT s3_path, content_type FROM {PHOTO_TABLE} WHERE id=%s", (pid,))
        r = cur.fetchone()
    except Exception:        # noqa: BLE001
        r = None
    finally:
        cur.close()
    if not r or not D.get("s3_down"):
        abort(404)
    return Response(D["s3_down"](r["s3_path"]), mimetype=r["content_type"],
                    headers={"Cache-Control": "private, max-age=86400"})


@bp.route("/scaffolding/stock/photos")
def stock_photos():
    """Every photo of one material (?material=) or of one requisition (?task=),
    newest first (JSON for the photo viewer)."""
    if not _me():
        return jsonify(error="signed out"), 401
    m = (request.args.get("material") or "").strip().upper()
    task = request.args.get("task", type=int)
    cur = _cur()
    try:
        if task:
            ph = [p for ps in _stock_photos(cur).values() for p in ps if p.get("task_id") == task]
            ph.sort(key=lambda p: (p["uploaded_at"], p["id"]), reverse=True)
        else:
            ph = _stock_photos(cur).get(m, [])
        names = {}
        if ph:
            cur.execute(f"SELECT id, alcovedb_2024.emp_name(uploaded_by) AS who FROM {PHOTO_TABLE} WHERE id IN ({','.join(['%s'] * len(ph))})",
                        [p["id"] for p in ph])
            names = {r["id"]: r["who"] for r in cur.fetchall()}
    finally:
        cur.close()
    return jsonify(photos=[{"url": url_for(".stock_photo", pid=p["id"]), "at": p["uploaded_at"].strftime("%d %b %Y, %H:%M"),
                            "by": names.get(p["id"]) or "",
                            "what": f"{p['stage'].title()} #{p['task_id']}" if p.get("task_id") and p.get("stage") else ""}
                           for p in ph])
