"""Shared helpers for the FMS Engine (fms_engine.py) and the FMS Designer
(fms_designer.py): DB connections, the DDL account, the per-FMS table DDL,
the active-employee list and S3 attachment upload.

Moved here from gfms_engine.py when the old flowchart FMS Creator (/gfms) was
removed on 01-Nov-2026 - the FMS Designer (/fms_designer) is the only FMS
builder now.
"""
from __future__ import annotations

import os
import re
import unicodedata
from datetime import datetime

import pymysql
from pymysql.cursors import DictCursor
from flask import current_app, request, session
from werkzeug.utils import secure_filename


REGISTRY_DB = "alcovedb_2024"


UPLOAD_SUBDIR = "fms_uploads"          # already exists under static/


_PRIV_ERRORS = (1044, 1142, 1045)


_DDL_USER = os.environ.get("GFMS_DDL_USER") or ""


_DDL_PASS = os.environ.get("GFMS_DDL_PASSWORD") or ""


if not _DDL_USER:
    try:
        from activity_logger import _LOG_DB_CONFIG as _ALC
        _DDL_USER = _ALC.get("user") or ""
        _DDL_PASS = _ALC.get("password") or ""
    except Exception:
        # No DDL account available — provisioning will fall back to the app
        # user, be refused, and tell the DBA which script to run. That is a
        # supported outcome, not a failure.
        pass


def _cfg():
    c = current_app.config
    return c["MYSQL_HOST"], c["MYSQL_USER"], c["MYSQL_PASSWORD"]


def _conn(db=REGISTRY_DB):
    # read/write timeouts as well as connect: without them a query that the
    # server never finishes answering hangs the worker thread indefinitely
    # instead of raising something the caller can report.
    host, user, pwd = _cfg()
    # Reused from db_pool (07-Nov-2026), one pool per database: close() gives
    # the connection back rolled back instead of closing it.
    import db_pool
    return db_pool.acquire(("fms_common", db), lambda: pymysql.connect(
        host=host, user=user, password=pwd, database=db,
        cursorclass=DictCursor, autocommit=False,
        charset="utf8mb4", connect_timeout=10,
        read_timeout=30, write_timeout=30))


def _ddl_conn(db=None):
    """Connection for CREATE DATABASE / CREATE TABLE. Prefers the DDL
    account and silently falls back to the app account, whose CREATE will
    normally be refused — the caller treats that as a soft failure."""
    host, user, pwd = _cfg()
    for u, p in ((_DDL_USER, _DDL_PASS), (user, pwd)):
        if not u:
            continue
        try:
            return pymysql.connect(host=host, user=u, password=p, database=db,
                                   cursorclass=DictCursor, autocommit=True,
                                   charset="utf8mb4", connect_timeout=10)
        except Exception:
            continue
    # Re-raise the app-account failure so the caller sees a real error code.
    return pymysql.connect(host=host, user=user, password=pwd, database=db,
                           cursorclass=DictCursor, autocommit=True,
                           charset="utf8mb4", connect_timeout=10)


def _errcode(exc):
    try:
        return exc.args[0]
    except Exception:
        return None


def _emp():
    return str(session.get("emp_code") or "").strip().upper()


def slugify(text, maxlen=48):
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower()
    s = re.sub(r"_+", "_", s)
    return (s or "fms")[:maxlen].strip("_")


def _csv(vals):
    seen, out = set(), []
    for v in vals or []:
        v = str(v or "").strip()
        if v and v.upper() not in seen:
            seen.add(v.upper())
            out.append(v)
    return ",".join(out)


def fms_table_ddl(db_name):
    """DDL for one generated FMS.

    The column sets are not free inventions — they are what APP.py's shared
    machinery introspects for:

      * `tasks.task_id` + `tasks.status` are the two columns
        _pc_fetch_pending_db() hard-requires; without them the Master Pending
        Tasks Dashboard skips the schema entirely.
      * `actual_emp_id`, `planned_end_time`, `1st_planned_end_time` and
        `actual_time` are what _em_resolve_live_fms_sources() picks up, which
        is what makes EM Score work with no config entry at all.
      * `task_updates.decision` / `actual_time` / `actual_emp_id` are the
        Quality Score "return" signal, in the same shape as the hand-written
        Triveni Cam Petty Cash FMS.
      * the `pc_follow_up_*` columns let a Process Coordinator log follow-ups
        against a generated task exactly as they do for every other FMS.

    Getting these names right is the entire reason a generated FMS is
    indistinguishable from a hand-written one downstream.
    """
    return (
        f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
        f"DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci",

        f"""CREATE TABLE IF NOT EXISTS `{db_name}`.`tasks` (
            task_id         INT NOT NULL AUTO_INCREMENT,
            task_name       VARCHAR(255) NULL,
            current_stage   VARCHAR(10)  NULL,
            from_stage      VARCHAR(10)  NULL,
            status          VARCHAR(50)  NULL,
            remark          TEXT NULL,
            attachment_path VARCHAR(255) NULL,
            attachment_path_2 VARCHAR(255) NULL,
            planned_end_time DATETIME NULL,
            submit_emp_id   VARCHAR(255) NULL,
            emp_id          VARCHAR(255) NULL,
            actual_emp_id   VARCHAR(255) NULL,
            location        VARCHAR(255) NULL,
            -- No hod_id: the HOD is the doer's live HOD_ID, read as
            -- alcovedb_2024.emp_hod(actual_emp_id).
            actual_time     DATETIME NULL,
            created_at      DATETIME NULL,
            allocate_emp_id VARCHAR(255) NULL,
            created_emp_id  VARCHAR(255) NULL,
            project         VARCHAR(255) NULL,
            task_details    VARCHAR(500) NULL,
            `1st_planned_end_time` DATETIME NULL,
            pc_update_stage VARCHAR(10)  NULL,
            fms_name        VARCHAR(50)  NULL,
            -- Process-Coordinator follow-up columns. Names come from APP.py's
            -- FOLLOWUP_COL_CANDIDATES; the PC dashboard writes only to the
            -- ones that exist, so spelling them exactly is what makes
            -- follow-ups work here without a special case.
            pc_planned_time      DATETIME NULL,
            pc_follow_up_count   INT NULL DEFAULT 0,
            pc_follow_up_remarks TEXT NULL,
            pc_follow_up_by_id   VARCHAR(50)  NULL,
            pc_follow_up_by_emp_code VARCHAR(50) NULL,
            -- 0 = cancelled (APP.py fms_cancel_task); every read filters on it.
            is_view         TINYINT(1)   NOT NULL DEFAULT 1,
            PRIMARY KEY (task_id),
            KEY idx_stage  (current_stage),
            KEY idx_status (status),
            KEY idx_doer   (actual_emp_id),
            KEY idx_planned(planned_end_time)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

        f"""CREATE TABLE IF NOT EXISTS `{db_name}`.`task_updates` (
            update_id       INT NOT NULL AUTO_INCREMENT,
            task_id         INT NULL,
            task_name       VARCHAR(255) NULL,
            from_stage      VARCHAR(10)  NULL,
            to_stage        VARCHAR(10)  NULL,
            remark          TEXT NULL,
            attachment_path VARCHAR(255) NULL,
            planned_end_time DATETIME NULL,
            decision        VARCHAR(10)  NULL,
            -- Widened from the VARCHAR(50) of the older hand-written tables:
            -- this holds a CSV of the entering stage's access list, and 50
            -- chars silently truncates mid-emp-code once a stage has more
            -- than about four watchers.
            emp_id          VARCHAR(500) NULL,
            actual_time     DATETIME NULL,
            allocate_emp_id VARCHAR(50)  NULL,
            project         VARCHAR(255) NULL,
            fms_name        VARCHAR(50)  NULL,
            -- Blame + actor columns, matching the hand-written FMS exactly.
            -- actual_emp_id is the doer the step bounced TO (i.e. whose work
            -- was wrong on a decision='No'), which is what Quality Score
            -- reads via blame_col. submit_emp_id / submit_id are the person
            -- who actually clicked; the Quality self_join style reads
            -- submit_id, the reject_queries style reads actual_emp_id, so
            -- both are present and populated.
            actual_emp_id   VARCHAR(50)  NULL,
            submit_emp_id   VARCHAR(50)  NULL,
            submit_id       VARCHAR(50)  NULL,
            PRIMARY KEY (update_id),
            KEY idx_task (task_id),
            KEY idx_decision (decision, actual_time),
            KEY idx_stage (from_stage, to_stage)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",

        f"""CREATE TABLE IF NOT EXISTS `{db_name}`.`pc_updates` (
            update_id       INT NOT NULL AUTO_INCREMENT,
            task_id         INT NULL,
            task_name       VARCHAR(255) NULL,
            from_stage      VARCHAR(10)  NULL,
            current_stage   VARCHAR(10)  NULL,
            planned_end_time DATETIME NULL,
            remark          TEXT NULL,
            next_planned_end_time DATETIME NULL,
            followup_stage  VARCHAR(10)  NULL,
            updated_at      DATETIME NULL,
            emp_id          VARCHAR(10)  NULL,
            actual_emp_code VARCHAR(255) NULL,
            -- No hod_emp_code: alcovedb_2024.emp_hod(actual_emp_code).
            `1st_planned_end_time` DATETIME NULL,
            submitted_at    TIMESTAMP NULL,
            fms_name        VARCHAR(50)  NULL,
            updated_by      VARCHAR(50)  NULL,
            PRIMARY KEY (update_id),
            KEY idx_task (task_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    )


_EMP_CACHE = {"rows": None, "at": None, "error": None}


_EMP_SQL = """
    SELECT Emp_Code           AS emp_code,
           Person_Accountable AS name,
           Department         AS department,
           Designation        AS designation,
           HOD_ID             AS hod_id,
           STATUS             AS status
      FROM alcovedb_2024.employee_master
"""


def _employee_rows_via_app():
    """Run the employee query on the connection the other ~740 routes use.

    Fallback for when this module's own pymysql connection is the broken
    part (driver, auth plugin, grant on a different host) while
    flask_mysqldb/MySQLdb is working fine. Costs nothing when unused and
    keeps the employee pickers working.
    """
    import sys
    A = sys.modules.get("APP")
    if A is None or not hasattr(A, "mysql"):
        return None
    from MySQLdb.cursors import DictCursor as _DC
    cur = A.mysql.connection.cursor(_DC)
    try:
        cur.execute(_EMP_SQL)
        return cur.fetchall()
    finally:
        try:
            cur.close()
        except Exception:
            pass


def active_employees(force=False):
    """[{emp_code, name, department, designation, hod_id, hod_name}] for every
    employee not marked INACTIVE in alcovedb_2024.employee_master.

    Cached for 10 minutes — the designer and engine read this on every load.
    On failure the last good list is kept and the reason is recorded in
    _EMP_CACHE['error'], which the designer can show. An empty picker used to be indistinguishable from
    a DB error here, which made it impossible to diagnose from the UI.
    """
    now = datetime.now()
    if (not force and _EMP_CACHE["rows"] and _EMP_CACHE["at"]
            and (now - _EMP_CACHE["at"]).total_seconds() < 600):
        return _EMP_CACHE["rows"]

    raw, errors = None, []
    for label, getter in (("pymysql", _employee_rows_pymysql),
                          ("flask_mysqldb", _employee_rows_via_app)):
        try:
            got = getter()
            if got is not None:
                raw = got
                break
        except Exception as exc:
            # _errcode() is args[0], which for a DB error is the numeric code
            # but for a plain exception is the whole message — including both
            # unconditionally prints it twice.
            code = _errcode(exc)
            prefix = f"[{code}] " if isinstance(code, int) else ""
            errors.append(f"{label}: {prefix}{exc}")

    if raw is None:
        _EMP_CACHE["error"] = " | ".join(errors) or "no database connection available"
        try:
            current_app.logger.error("fms: employee fetch failed — %s",
                                     _EMP_CACHE["error"])
        except Exception:
            pass
        return _EMP_CACHE["rows"] or []

    # Index by code first so HOD names resolve without a second query.
    by_code, rows = {}, []
    for r in raw:
        code = str(r.get("emp_code") or "").strip()
        if code:
            by_code[code.upper()] = r
    for code_u, r in by_code.items():
        # Anything not explicitly INACTIVE counts as active — matches
        # APP.py's _quality_active_codes(), which uses STATUS <> 'INACTIVE'
        # and so also keeps 'NOTICE PERIOD' and blank/NULL rows.
        if str(r.get("status") or "").strip().upper() == "INACTIVE":
            continue
        hod = by_code.get(str(r.get("hod_id") or "").strip().upper()) or {}
        rows.append({
            "emp_code":    str(r.get("emp_code") or "").strip(),
            "name":        str(r.get("name") or "").strip()
                           or str(r.get("emp_code") or "").strip(),
            "department":  str(r.get("department") or "").strip(),
            "designation": str(r.get("designation") or "").strip(),
            "hod_id":      str(r.get("hod_id") or "").strip(),
            "hod_name":    str(hod.get("name") or "").strip(),
        })
    rows.sort(key=lambda e: (e["name"] or "").lower())

    if not rows:
        # Reached the table but nothing came back — a real signal, not a
        # connection problem, so say so rather than showing a blank list.
        _EMP_CACHE["error"] = (f"employee_master returned {len(raw)} row(s), none "
                               f"of them active")
    else:
        _EMP_CACHE["error"] = None
    _EMP_CACHE["rows"] = rows
    _EMP_CACHE["at"] = now
    return rows


def _employee_rows_pymysql():
    conn = _conn(REGISTRY_DB)
    try:
        with conn.cursor() as cur:
            cur.execute(_EMP_SQL)
            return cur.fetchall()
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _app_s3():
    """APP.py's S3 layer, resolved lazily from sys.modules.

    Not a module-scope import: APP.py imports THIS module, so importing it
    back at module scope would be circular. By the time any request runs,
    APP is fully loaded and this is just a dict lookup.

    When the app is started as `python APP.py` the module is '__main__',
    not 'APP', and sys.modules['APP'] is missing; both are tried, and only a
    module that really carries the S3 layer counts.
    """
    import sys
    for name in ("APP", "__main__"):
        A = sys.modules.get(name)
        if A is not None and hasattr(A, "s3_upload_bytes"):
            return A
    return None


def _save_upload(fms_key, field="attachment"):
    """Store an attachment in S3 and return the relative path written into
    `attachment_path` (or, for field="attachment2", `attachment_path_2`), or
    None when nothing was uploaded in that field.

    S3 only, deliberately — never local disk. The app runs as containers
    behind Docker Compose, so a file written to static/fms_uploads would die
    with the container, be invisible to the other replica, and never be
    backed up. Production has S3_ENABLED=1 with S3_WRITE_LOCAL=0 for exactly
    that reason, and .github/scripts/check-attachment-storage.sh ratchets
    against new local-disk attachment code.

    Reads need no special handling: the templates link attachments with
    url_for('static', filename=<this path>), and APP.py's _s3_install()
    rebinds the `static` view to serve managed prefixes straight from S3.

    Returns None if S3 is not configured — the task still saves, just
    without the file, which is far better than writing it somewhere it will
    silently vanish from.
    """
    f = request.files.get(field)
    if not f or not f.filename:
        return None

    name = secure_filename(f.filename)[:150] or "attachment"
    name = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{name}"
    rel = f"{UPLOAD_SUBDIR}/{slugify(fms_key)}/{name}"

    A = _app_s3()
    if A is None:
        current_app.logger.error(
            "fms: cannot store attachment %s — APP's S3 layer was not found "
            "in sys.modules ('APP' or '__main__').", rel)
        return None
    try:
        static_rel = f"static/{rel}"
        if not A.s3_is_managed(static_rel):
            current_app.logger.error(
                "fms: refusing to store attachment %s — S3 is not configured "
                "(S3_ENABLED/S3_BUCKET), and attachments are never written to "
                "local disk.", static_rel)
            return None
        A.s3_upload_bytes(static_rel, f.read(), content_type=f.mimetype)
        return rel
    except Exception:
        current_app.logger.exception("fms: attachment upload of static/%s failed", rel)
        return None
