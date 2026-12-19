"""
FMS Engine (phase 1)  —  run any FMS whose definition lives in the database.
============================================================================

Design: docs/FMS_ENGINE_DESIGN.md.  Tables: sql/fms_engine/01_schema.sql
(`alcovedb_2024.fms_*`, already on the live server).

What this module does
---------------------
A definition (`fms_definition` + the current `fms_version`'s `fms_step`,
`fms_step_decision`, `fms_edge`, `fms_form`/`fms_form_field`) is enough to
raise and move tasks of that FMS on its EXISTING tables
(`<task_db>.tasks`, `task_updates`).  Nothing here alters those tables:
`fms_definition.column_map` (or, when it is NULL, a map detected from
information_schema) says which real column plays which engine role, and any
role a schema does not have is simply not written.

Names and HODs are never written anywhere: rows carry employee codes only;
names come from `alcovedb_2024.emp_name(code)`, HODs from
`alcovedb_2024.emp_hod(code)` (see the memory note "Employee master is the
only employee table").

Phase 1 converts no FMS and changes no existing route.  The blueprint lives
under /fms/<key>, and a key only resolves once someone has written its
definition rows.

Public surface (all importable; the routes are thin wrappers):

    fms_def(fms_key, version=None)            -> definition dict (60 s cache)
    fms_def_by_db(task_db)                    -> definition dict or None
    fms_def_bust(fms_key=None)
    fms_detect_column_map(task_db)            -> {"tasks": {...}, "task_updates": {...}, "pc_updates": {...}}
    fms_holidays(force=False)                 -> {date, ...}   (alcove_checklist.holidaylist, 6 h cache)
    fms_deadline(start, tat_value, tat_unit="hours", holidays=None) -> datetime
    fms_step_deadline(step, now, created_at=None, anchor_time=None, holidays=None) -> datetime
    fms_assignees(step, task, values, lookups=None) -> (actual_doer_code, pool_csv)
    fms_step_options(defn, step_code)         -> [decision dicts]
    fms_first_step(defn, ctx=None)            -> plan dict
    fms_next_step(defn, step_code, decision=None, is_child=False, ctx=None) -> plan dict
    fms_route_context(raiser, from_stage, project, values, hods) -> ctx for conditional arrows
    fms_parse_condition(v) / fms_condition_matches(cond, ctx) / fms_condition_errors(cond)
    fms_validate_values(fields, values, files=None) -> [error, ...]
    fms_raise(fms_key, task_name, project, values, files, raiser_code, source="manual", ...) -> task_id
    fms_submit(fms_key, task_id, decision_label, remark, values, files, emp_code, ...) -> dict
        (both take at=<datetime>: a machine feed's own time, fms_event_time)
    fms_cancel(fms_key, task_id, remark, attachment, emp_code) -> bool
    fms_schedule_due(schedule, now)           -> slot string or None
    fms_task_name_from_template(template, d)  -> str
    fms_schedule_tick(claim=None, now=None)   -> [(schedule_id, task_id), ...]
    fms_is_designer(emp_code)                 -> bool

  Multi-schema flows (docs/FMS_ENGINE_DESIGN.md §8, all opt-in):
    fms_enter_deadline(defn, to, now, via, rework, ...) -> (deadline, "arrow"|"rework"|"step")
    fms_calendar_days_deadline / fms_month_day_deadline / fms_apply_floor / fms_task_slot
    fms_link_values(mapping, src, submitter) / fms_link_once / fms_gather_ready(spec, siblings)
    fms_link_mapping_errors(mapping) / fms_await_ready(children) / fms_await_recheck(fms_key, task_id=None)
    fms_blame_step(defn, step, came_from, sent_to)   ('@from' / '@target')
    fms_project_values(tc) / fms_task_project(value, rows, project_values) / fms_fixed_project(defn)
    fms_schedule_fire(schedule_id, slot_date, emp, force=False) / fms_schedule_slots(s, since, until)
    fms_split_child_project(defn, parent_project, branch)  (tracker_config.split_project_from_branch)
    fms_join_recheck(fms_key, task_id=None)   release split parents whose children all finished
    fms_step_task_columns(defn, form_id, values) / fms_step_prefill(fields, raw)
    fms_first_planned_value(v, at) / fms_attachment_candidates(rel, legacy_folder)

  Public registration forms (New Vendor Registration, opt-in):
    fms_public_page(defn) / fms_public_input_names(fields, inputs)  tracker_config.public_page:
        the public raise renders the FMS's own template and reads its own input names
    fms_task_name_with_id(name, task_id)      task_name_template "VENDOR-{task_id}"
    fms_column_read_only(field)               validation.task_column_read_only: read the column, never write it
    fms_multi_split(value, options)           multiselect options that contain commas
    fms_engine_init(app, claim=None)          -> registers the blueprint + the minute scheduler

  HR Exit (opt-in, docs/FMS_ENGINE_DESIGN.md section 15):
    doer map "fallback" / "exclude" / "active_only" (fms_map_lookup(..., active=))
    link "__raiser": "@<key>" / "@__doer"     (fms_link_values)
    tracker_config.next_update_id             task_updates.update_id = MAX + 1
"""

from __future__ import annotations

import io
import json
import logging
import math
import mimetypes
import os
import re
import sys
import threading
import time as _time
from datetime import datetime, date, time, timedelta
from urllib.parse import quote, urlencode

from flask import (Blueprint, render_template, request, session, redirect,
                   url_for, flash, abort, send_file, current_app, jsonify)

# Shared helpers from fms_common.py: the
# pymysql connection factory (own connection, never the request-scoped one),
# the S3-only attachment saver, the session emp helper and the cached active
# employee list for pickers.
import fms_task_sheet
from fms_common import (_conn, _errcode, _save_upload, _emp, _csv,
                         active_employees)

log = logging.getLogger("fms_engine")

fms_bp = Blueprint("fms_engine", __name__, url_prefix="/fms")

REG = "alcovedb_2024"
CANCEL_TABLE = "alcovedb_2024.fms_task_cancellations"

# Keys that would collide with existing /fms/... routes or this blueprint's
# own static segments.
RESERVED_KEYS = {"public", "designer", "cancel_task", "lmmm", "api"}

# 1 day of TAT = 8.5 working hours (design §1).
DAY_HOURS = 8.5
WORK_OPEN = time(10, 0)
CLOSE_WEEKDAY = time(18, 30)
CLOSE_SATURDAY = time(16, 30)

WORK_TYPES = ("process", "decision", "form")
# 'Returned': a task that ended at a Return-to-FMS node with __then
# "returned" (cross-FMS hand-off, §10 of docs/FMS_ENGINE_DESIGN.md).  No
# engine FMS writes it otherwise (dochandover's 6 old 'Returned' rows are
# soft-deleted).
# 'Canceled' (one L): what several coded FMS wrote on a cancel while leaving
# the row visible at the stage it was cancelled at (e.g. BOQ / Estimation,
# 34 rows at BP1 / BP2 / BP5 ...); never a live task.
DONE_STATUSES = ("Completed", "Cancelled", "Done", "Returned", "Canceled", "Stopped")
# "Stopped": shown for a task sitting at a 'stop' step whose row still says
# Pending (New Contractor Registration: 33 stopped on 18-Sep-2026 before the
# engine closed tasks at a stop step) - see _list_tasks.


def fms_done_statuses(defn):
    """DONE_STATUSES plus the definition's tracker_config.closed_statuses
    (old spellings of a finished task, e.g. 'Canceled'). Pure."""
    extra = tuple(s for s in ((defn or {}).get("closed_statuses") or ()) if s not in DONE_STATUSES)
    return DONE_STATUSES + extra


WAITING_STATUS = "Waiting"        # a split parent waiting at its join
RETURNED_STATUS = "Returned"
# A step-form field's show_if may name this "field": the decision pressed
# (checked on submit; the form shows the field without an HTML required).
DECISION_KEY = "__decision"

# fms_step.deadline_rule values (calendar_days / month_day need
# sql/fms_engine/13_budget_actual_features.sql for the ENUM; the engine reads
# whatever string the row has).
DEADLINE_RULES = ("after_previous", "after_raise", "fixed_time", "after_step",
                  "calendar_days", "month_day", "field_date")
# 'field_date' (sql/fms_engine/20_field_date_deadline_rule.sql): the date a
# form field holds (or the tasks column it fills), deadline_anchor_step =
# '@<field_key>', tat_value = signed days (fms_field_date_deadline).
# quality_blame_step specials: the step the task came from / the step a "No"
# sends it to (fms_blame_step).
BLAME_SPECIALS = ("@from", "@target")

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MONTHS_LOW = tuple(m.lower() for m in MONTHS)

_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")


class FmsError(Exception):
    """A user-facing refusal (bad decision, not your task, ...)."""


# ══════════════════════════════════════════════════════════════════════════
#  SMALL HELPERS
# ══════════════════════════════════════════════════════════════════════════

def _ident(name):
    if not name or not _IDENT.match(str(name)):
        raise FmsError(f"Unsafe identifier {name!r}.")
    return str(name)


def _q(db, table):
    return f"`{_ident(db)}`.`{_ident(table)}`"


def _codes(csv):
    out, seen = [], set()
    for c in re.split(r"[,\s;]+", str(csv or "")):
        c = c.strip().upper()
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def _jload(v, default=None):
    if v is None or v == "":
        return default
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except Exception:
        return default


def _close_time(d):
    return CLOSE_SATURDAY if d.weekday() == 5 else CLOSE_WEEKDAY


# ══════════════════════════════════════════════════════════════════════════
#  HOLIDAYS + DEADLINES  (pure; the holiday set is injectable for tests)
# ══════════════════════════════════════════════════════════════════════════

_HOL = {"dates": None, "at": 0.0, "error": None}
_HOL_LOCK = threading.Lock()


def fms_holidays(force=False):
    """{date, ...} from alcove_checklist.holidaylist (every location, the
    same list the Checklist skips - owner, 10-Nov-2026: "All fms should skip
    all days from alcove_checklist holidays"; it was alcovedb_2024.
    v_fms_holidays, which lacked 11-Nov Bhai Dooj and had 04-Mar / 21-Nov
    extra), cached 6 hours.  On failure keeps the last good set (empty if
    none) and records the reason in _HOL['error']."""
    with _HOL_LOCK:
        if (not force and _HOL["dates"] is not None
                and _time.time() - _HOL["at"] < 6 * 3600):
            return _HOL["dates"]
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT DISTINCT `date` AS holiday_date FROM alcove_checklist.holidaylist "
                            "WHERE `date` IS NOT NULL")
                dates = set()
                for r in cur.fetchall():
                    d = r.get("holiday_date")
                    if isinstance(d, datetime):
                        d = d.date()
                    if isinstance(d, date):
                        dates.add(d)
        finally:
            conn.close()
        with _HOL_LOCK:
            _HOL.update(dates=dates, at=_time.time(), error=None)
    except Exception as exc:
        with _HOL_LOCK:
            _HOL["error"] = f"holiday calendar unreachable ({_errcode(exc)})"
            if _HOL["dates"] is None:
                _HOL["dates"] = set()
    return _HOL["dates"]


def _working_day(d, hol):
    return d.weekday() != 6 and d not in hol


def _next_working_start(d, hol):
    """10:00 on the first working day on or after date `d`."""
    for _ in range(3660):
        if _working_day(d, hol):
            return datetime.combine(d, WORK_OPEN)
        d += timedelta(days=1)
    raise FmsError("No working day within ten years — holiday calendar is broken.")


def _to_working(dt, hol):
    """dt itself when it is inside working time, else the next working start."""
    d = dt.date()
    if not _working_day(d, hol) or dt.time() >= _close_time(d):
        return _next_working_start(d + timedelta(days=1), hol)
    if dt.time() < WORK_OPEN:
        return datetime.combine(d, WORK_OPEN)
    return dt


def fms_tat_hours(tat_value, tat_unit="hours"):
    try:
        v = float(tat_value or 0)
    except (TypeError, ValueError):
        v = 0.0
    v = max(0.0, min(v, 24 * 3650))
    return v * DAY_HOURS if str(tat_unit or "hours").lower() == "days" else v


def fms_deadline(start, tat_value, tat_unit="hours", holidays=None):
    """`start` + TAT in working time.

    Working time: Mon–Fri 10:00–18:30 (8.5 h), Sat 10:00–16:30 (6.5 h),
    Sunday and fms_holidays() dates (alcove_checklist.holidaylist) off.  TAT is in hours; a day is 8.5 h.
    A start outside working time begins at the next working start.  A TAT
    that ends exactly at closing time returns closing time (not 10:00 next
    day).  Microseconds are dropped.
    """
    hol = fms_holidays() if holidays is None else holidays
    remaining = timedelta(seconds=round(fms_tat_hours(tat_value, tat_unit) * 3600))
    cur = _to_working(start.replace(microsecond=0), hol)
    while remaining > timedelta(0):
        close = datetime.combine(cur.date(), _close_time(cur.date()))
        avail = close - cur
        if remaining <= avail:
            return cur + remaining
        remaining -= avail
        cur = _next_working_start(cur.date() + timedelta(days=1), hol)
    return cur


def _clamp_time(d, t):
    if t < WORK_OPEN:
        return WORK_OPEN
    close = _close_time(d)
    return close if t > close else t


def _as_time(v):
    if v is None or v == "":
        return None
    if isinstance(v, time):
        return v
    if isinstance(v, timedelta):              # MySQL TIME via pymysql
        secs = int(v.total_seconds()) % 86400
        return time(secs // 3600, (secs % 3600) // 60, secs % 60)
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", str(v).strip())
    if m:
        return time(min(23, int(m.group(1))), min(59, int(m.group(2))),
                    min(59, int(m.group(3) or 0)))
    return None


def fms_fixed_deadline(start, tat_value, tat_unit, fixed, holidays=None):
    """Deadline for deadline_rule='fixed_time'.

    * TAT in days (or none): the N-th working day (N = ceil(tat)) counted from
      the start day at `fixed` (clamped into that day's working window).
      Day 0 is the start day when it is a working day and `fixed` has not
      passed yet, else the next working day.  "1 day at 18:00" raised Monday
      11:00 is Tuesday 18:00.
    * TAT in hours: the first `fixed` o'clock at or after start + TAT.
    """
    hol = fms_holidays() if holidays is None else holidays
    fixed = _as_time(fixed) or CLOSE_WEEKDAY
    start = start.replace(microsecond=0)
    if str(tat_unit or "hours").lower() == "hours" and fms_tat_hours(tat_value) > 0:
        base = fms_deadline(start, tat_value, "hours", hol)
        d = base.date()
        for _ in range(3660):
            if _working_day(d, hol):
                cand = datetime.combine(d, _clamp_time(d, fixed))
                if cand >= base:
                    return cand
            d += timedelta(days=1)
        raise FmsError("No working day within ten years.")
    n = int(math.ceil(float(tat_value or 0) - 1e-9)) if tat_value else 0
    d = start.date()
    if not (_working_day(d, hol) and start <= datetime.combine(d, _clamp_time(d, fixed))):
        d = _next_working_start(d + timedelta(days=1), hol).date()
    for _ in range(max(0, n)):
        d = _next_working_start(d + timedelta(days=1), hol).date()
    return datetime.combine(d, _clamp_time(d, fixed))


def _roll_working(d, hol):
    """`d` itself when it is a working day, else the next working day."""
    for _ in range(3660):
        if _working_day(d, hol):
            return d
        d += timedelta(days=1)
    raise FmsError("No working day within ten years — holiday calendar is broken.")


def _at_close_or(d, t):
    """datetime on day d at `t` (None = that day's closing time), clamped
    into the day's working window (Saturday closes 16:30)."""
    t = _as_time(t)
    return datetime.combine(d, _clamp_time(d, t) if t else _close_time(d))


def fms_calendar_days_deadline(base, days, at=None, holidays=None):
    """deadline_rule 'calendar_days': the date `base` + N CALENDAR days
    (N = ceil(days)), rolled forward past Sundays / holidays, at `at`
    (None = closing time), clamped to that day's close."""
    hol = fms_holidays() if holidays is None else holidays
    if isinstance(base, datetime):
        base = base.date()
    try:
        n = int(math.ceil(float(days or 0) - 1e-9))
    except (TypeError, ValueError):
        n = 0
    d = _roll_working(base + timedelta(days=max(0, min(n, 3650))), hol)
    return _at_close_or(d, at)


def fms_field_date_deadline(base, days, at=None, holidays=None):
    """deadline_rule 'field_date': a date the task holds (a form field / its
    tasks column, e.g. FMS Purchase's PO delivery date) +/- N days at `at`
    (None = closing time).

    * N >= 0: N times "next day, then on past Sunday / holidays" (the old
      Purchase "+D1TAM10:30"), the day itself rolled when N = 0; the time
      clamped into that day's working window (Saturday closes 16:30).
    * N < 0: N CALENDAR days before, not rolled and not clamped ("-D2TPM6:30",
      two days before the delivery date at 18:30, whatever day that is).
    `base` None = today."""
    hol = fms_holidays() if holidays is None else holidays
    if isinstance(base, datetime):
        base = base.date()
    base = base or date.today()
    try:
        n = int(round(float(days or 0)))
    except (TypeError, ValueError):
        n = 0
    n = max(-3650, min(n, 3650))
    if n < 0:
        t = _as_time(at) or CLOSE_WEEKDAY
        return datetime.combine(base + timedelta(days=n), t)
    d = base
    for _ in range(n):
        d = _roll_working(d + timedelta(days=1), hol)
    return _at_close_or(_roll_working(d, hol), at)


def fms_field_date_value(defn, anchor, task=None, values=None):
    """The date a 'field_date' step counts from: deadline_anchor_step is
    '@<field_key>'; the value being submitted / stored for that field, else
    the tasks column a form field with that key fills (old rows), else a
    tasks column of that very name.  None when there is none (= today)."""
    key = str(anchor or "").strip()
    if not key.startswith("@") or key.lower() == "@slot":
        return None
    key = key[1:]
    v = (values or {}).get(key)
    raw = (task or {}).get("raw") or {}
    if v in (None, ""):
        col = fms_field_task_column(defn, key)
        v = raw.get(col) if col else None
        if v in (None, ""):
            v = raw.get(key)
    d = _as_date(v)
    # A placeholder date (the ERP's 0001-01-01 for "no delivery date yet")
    # is no date: counting -N days back from it overflowed datetime and
    # the submit died with a 500 (FMS Purchase PD2 -> PD3, task #3589).
    return d if d and d.year >= 1900 else None


def fms_field_task_column(defn, field_key):
    """The tasks column a form field `field_key` fills (task_column), None
    when no form of the definition maps that field onto a column."""
    for fields in ((defn or {}).get("forms") or {}).values():
        for f in fields:
            if f.get("field_key") == field_key and f.get("task_column") \
                    and _IDENT.match(str(f["task_column"])):
                return f["task_column"]
    # tracker_config.raiser_fields: a value the raise fills with the raiser's
    # code also reads back from its column (rows written before the engine).
    return fms_raiser_fields(defn).get(field_key)


def fms_raiser_fields(defn):
    """tracker_config.raiser_fields = {"<field_key>": "<tasks column>"}
    (opt-in, HR Recruitment's hod_id): at raise the raiser's code is the
    value of each such field unless the raise supplies one; it is stored in
    fms_task_value and written to that tasks column.  Pure."""
    rf = ((defn or {}).get("tracker_config") or {}).get("raiser_fields")
    if not isinstance(rf, dict):
        return {}
    return {str(k): str(v) for k, v in rf.items()
            if str(k or "").strip() and _IDENT.match(str(v or ""))}


def fms_raiser_values(defn, values, raiser):
    """Pure: `values` plus the raiser's code under every raiser_fields key
    the raise did not answer (never for SYSTEM / PUBLIC)."""
    out = dict(values or {})
    r = str(raiser or "").strip().upper()
    if not r or r in ("SYSTEM", "PUBLIC"):
        return out
    for k in fms_raiser_fields(defn):
        if str(out.get(k) or "").strip() == "":
            out[k] = r
    return out


def fms_month_day_deadline(period, day, at=None, holidays=None):
    """deadline_rule 'month_day' (and the floor): day N of the month of
    `period` (a date; past the month's end = its last day), rolled forward
    past Sundays / holidays, at `at` (None = closing time)."""
    hol = fms_holidays() if holidays is None else holidays
    if isinstance(period, datetime):
        period = period.date()
    try:
        n = int(float(day or 1))
    except (TypeError, ValueError):
        n = 1
    first = period.replace(day=1)
    last = ((first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)).day
    d = _roll_working(first.replace(day=max(1, min(n, last))), hol)
    return _at_close_or(d, at)


_SLOT_NAME = re.compile(r"(?i)(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[-_ /]?(\d{4}|\d{2})(?!\d)")


def fms_task_slot(values=None, task_name=None, created_at=None):
    """The period date of a task: its schedule slot (`__slot`, carried
    through links), else the month named in the task name ("BAS-Oct-26",
    "BAC-AUG-26" -> the 1st of that month: tasks raised before the engine),
    else the raise date.  None when nothing is known."""
    v = (values or {}).get("__slot")
    d = _as_date(v) if v else None
    if d:
        return d
    hits = _SLOT_NAME.findall(str(task_name or ""))
    if hits:
        mon, yy = hits[-1]
        y = int(yy) if len(yy) == 4 else 2000 + int(yy)
        return date(y, MONTHS_LOW.index(mon.lower()[:3]) + 1, 1)
    return _as_date(created_at)


def fms_step_deadline(step, now, created_at=None, anchor_time=None, holidays=None, slot=None):
    """Deadline for entering `step` at `now`, per its deadline_rule:

    after_previous  now + TAT (default)
    after_raise     task's raise time + TAT
    after_step      completion time of deadline_anchor_step (anchor_time,
                    supplied by the caller from task_updates) + TAT
    fixed_time      see fms_fixed_deadline(), counted from now
    calendar_days   date + tat_value CALENDAR days at fixed_time (None =
                    closing time), rolled past Sunday / holidays; the date is
                    the task's slot when deadline_anchor_step is '@slot',
                    else today (fms_calendar_days_deadline)
    month_day       day tat_value of the slot's month at fixed_time (None =
                    closing time), rolled past Sunday / holidays
    field_date      the date in anchor_time (a form field's date, see
                    fms_field_date_value) +/- tat_value days at fixed_time
                    (fms_field_date_deadline)
    then, for any rule, floor_month_day (+ floor_time): the deadline is never
    earlier than that day of the slot's month (fms_month_day_deadline).
    `slot` = fms_task_slot(...) (a date); None = the date of `now`.
    """
    hol = fms_holidays() if holidays is None else holidays
    rule = (step.get("deadline_rule") or "after_previous").lower()
    tv, tu = step.get("tat_value"), step.get("tat_unit") or "hours"
    period = _as_date(slot) or now.date()
    if rule == "fixed_time":
        out = fms_fixed_deadline(now, tv, tu, step.get("fixed_time"), hol)
    elif rule == "calendar_days":
        base = period if str(step.get("deadline_anchor_step") or "").strip().lower() == "@slot" \
            else now.date()
        out = fms_calendar_days_deadline(base, tv, step.get("fixed_time"), hol)
    elif rule == "month_day":
        out = fms_month_day_deadline(period, tv, step.get("fixed_time"), hol)
    elif rule == "field_date":
        # anchor_time carries the field's date (fms_field_date_value); None = today
        out = fms_field_date_deadline(anchor_time or now.date(), tv, step.get("fixed_time"), hol)
    else:
        if rule == "after_raise":
            base = created_at or now
        elif rule == "after_step":
            base = anchor_time or now
        else:
            base = now
        out = fms_deadline(base, tv, tu, hol)
    return fms_apply_floor(step, out, period, hol)


def fms_apply_floor(step, deadline, period, holidays=None):
    """max(deadline, day floor_month_day of `period`'s month at floor_time)."""
    fd = step.get("floor_month_day")
    if fd in (None, "", 0, "0"):
        return deadline
    hol = fms_holidays() if holidays is None else holidays
    floor = fms_month_day_deadline(_as_date(period) or deadline.date(), fd, step.get("floor_time"), hol)
    return max(deadline, floor)


def fms_edge_tat(defn, via, to_code):
    """(tat_value, tat_unit) of the arrow `via` = (from_step, branch) ->
    to_code when that arrow carries its own TAT (fms_edge.tat_value), else
    None.  The branch compares case-insensitively."""
    if not via or not to_code:
        return None
    frm, branch = via[0], str(via[1] or "").strip().lower()
    for e in (defn.get("edges") or {}).get(frm, []):
        if e["to"] == to_code and e["branch"].lower() == branch and e.get("tat_value") is not None:
            return e["tat_value"], e.get("tat_unit") or "hours"
    return None


def fms_enter_deadline(defn, to_code, now, via=None, rework=False, created_at=None,
                       anchor_time=None, slot=None, holidays=None):
    """Deadline of a task entering step `to_code` at `now`, and which rule
    gave it ("arrow" | "rework" | "step"):

      1. the arrow it came along (`via` = (from_step, branch)) has a TAT
         -> now + that TAT;
      2. else `rework` (the step it leaves had been left before: a rework
         loop) and the step has rework_tat_value -> now + that TAT;
      3. else the step's own deadline_rule (fms_step_deadline), with its
         floor_month_day.
    The floor belongs to the step's own rule: an arrow / rework TAT (a
    re-entry, e.g. Duets P5A -> P3A 8.5 h) is not floored."""
    hol = fms_holidays() if holidays is None else holidays
    st = defn["steps"][to_code]
    et = fms_edge_tat(defn, via, to_code)
    if et:
        return fms_deadline(now, et[0], et[1], hol), "arrow"
    if rework and st.get("rework_tat_value") is not None:
        return fms_deadline(now, st["rework_tat_value"], st.get("rework_tat_unit") or "hours", hol), "rework"
    return fms_step_deadline(st, now, created_at=created_at, anchor_time=anchor_time,
                             holidays=hol, slot=slot), "step"


# ── Deadline explanations ─────────────────────────────────────────────────
#  "Why is this due then?"  (Vendor Registration raised 18:00, P2 due next
#  day 11:00; "is the Task 51 TAT wrong?").  fms_deadline_explain() recomputes
#  the deadline with the SAME functions and inputs the engine used and words
#  it; when the recomputed time is not the stored one (set by hand, an older
#  rule, an extension) it says only "Due <time> (<rule> <n> <unit>)", so the
#  text can never contradict the deadline it sits next to.

_EXPLAIN_TOL = timedelta(seconds=90)
_RULE_WORDS = {"after_previous": "after the previous step", "after_raise": "after raise",
               "after_step": "after step", "fixed_time": "working days at a fixed time",
               "calendar_days": "calendar days", "month_day": "day of the month",
               "field_date": "days from a date on the form"}


def _xw(dt):
    return f"{dt:%a %d-%b %H:%M}"


def _xd(d):
    return f"{d:%a %d-%b}"


def _xnum(v):
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f == int(f) else f"{f:g}"


def _xdur(td):
    m = int(round(td.total_seconds() / 60))
    h, m = divmod(m, 60)
    if not h:
        return f"{m} min"
    return f"{h} h" + (f" {m} min" if m else "")


def _xtat(tv, tu):
    n = _xnum(tv)
    if str(tu or "hours").lower() == "days":
        return f"{n} working day{'' if n == '1' else 's'} ({_xnum(fms_tat_hours(tv, 'days'))} office hours)"
    return f"{n} working hour{'' if n == '1' else 's'}"


def _xoff_reason(dt, hol):
    """Why `dt` is outside working time (None when it is inside)."""
    d = dt.date()
    if d in hol:
        return "a holiday"
    if d.weekday() == 6:
        return "a Sunday"
    if dt.time() >= _close_time(d):
        return f"after the {_close_time(d):%H:%M} close"
    if dt.time() < WORK_OPEN:
        return f"before the {WORK_OPEN:%H:%M} opening"
    return None


def _xskipped(d0, d1, hol):
    """Non-working days strictly between dates d0 and d1, worded."""
    out, d = [], d0 + timedelta(days=1)
    while d < d1 and len(out) < 60:
        if not _working_day(d, hol):
            out.append(f"holiday {_xd(d)}" if d in hol else _xd(d))
        d += timedelta(days=1)
    if not out:
        return ""
    return (", ".join(out) if len(out) <= 3 else f"{len(out)} Sundays / holidays") + " skipped"


def _xsplit(start, tv, tu, hol):
    """[(date, used)] of the working-time walk fms_deadline makes, and its end."""
    remaining = timedelta(seconds=round(fms_tat_hours(tv, tu) * 3600))
    cur, parts = _to_working(start.replace(microsecond=0), hol), []
    for _ in range(4000):
        if remaining <= timedelta(0):
            break
        close = datetime.combine(cur.date(), _close_time(cur.date()))
        used = min(remaining, close - cur)
        parts.append((cur.date(), used))
        remaining -= used
        if remaining <= timedelta(0):
            return parts, cur + used
        cur = _next_working_start(cur.date() + timedelta(days=1), hol)
    return parts, cur


def _explain_working(base, tv, tu, hol, what, verb):
    """(deadline, text) for base + TAT in working time (fms_deadline)."""
    deadline = fms_deadline(base, tv, tu, hol)
    head = f"{_xtat(tv, tu)} {what}"
    base = base.replace(microsecond=0)
    start = _to_working(base, hol)
    bits = [f"{verb} {_xw(base)}"]
    why = _xoff_reason(base, hol)
    if start != base and why:
        bits[0] += f", {why}, so the clock starts {_xw(start)}"
    parts, end = _xsplit(base, tv, tu, hol)
    if end == deadline and 1 < len(parts) <= 3:
        bits.append(", ".join(f"{_xdur(u)} on {_xd(d)}" for d, u in parts))
    elif end == deadline and len(parts) > 3:
        bits.append(f"spread over {len(parts)} working days")
    skip = _xskipped(start.date(), deadline.date(), hol)
    if skip:
        bits.append(skip)
    return deadline, f"{head} ({'; '.join(bits)})"


def _xroll(target, d, hol):
    if d == target:
        return ""
    why = "a holiday" if target in hol else "a Sunday"
    return f"; {_xd(target)} is {why}, so the next working day"


def _xat(d, at):
    t = _as_time(at)
    return f"at {_clamp_time(d, t):%H:%M}" if t else "at closing time"


def _explain_rule(step, now, created_at, anchor_time, slot, hol, anchor_label=None):
    """(raw deadline before the floor, text) for the step's own deadline_rule;
    each branch calls the function fms_step_deadline calls, with its inputs."""
    rule = (step.get("deadline_rule") or "after_previous").lower()
    tv, tu = step.get("tat_value"), step.get("tat_unit") or "hours"
    period = _as_date(slot) or now.date()
    if rule == "fixed_time":
        fixed = _as_time(step.get("fixed_time")) or CLOSE_WEEKDAY
        out = fms_fixed_deadline(now, tv, tu, step.get("fixed_time"), hol)
        if str(tu or "hours").lower() == "hours" and fms_tat_hours(tv) > 0:
            return out, (f"{_xtat(tv, tu)} after this step started ({_xw(now)}), "
                         f"then the next {fixed:%H:%M}")
        n = int(math.ceil(float(tv or 0) - 1e-9)) if tv else 0
        late = not (_working_day(now.date(), hol)
                    and now <= datetime.combine(now.date(), _clamp_time(now.date(), fixed)))
        why = (f"; it started {_xw(now)}, " + (_xoff_reason(now, hol) or f"after {fixed:%H:%M}")
               + ", so counting from the next working day") if late else f"; started {_xw(now)}"
        days = (f"{n} working day{'' if n == 1 else 's'} after this step started"
                if n > 0 else "the day this step started")
        return out, f"{days}, at {_clamp_time(out.date(), fixed):%H:%M}{why}"
    if rule == "calendar_days":
        slot_based = str(step.get("deadline_anchor_step") or "").strip().lower() == "@slot"
        base = period if slot_based else now.date()
        out = fms_calendar_days_deadline(base, tv, step.get("fixed_time"), hol)
        try:
            n = int(math.ceil(float(tv or 0) - 1e-9))
        except (TypeError, ValueError):
            n = 0
        target = base + timedelta(days=max(0, min(n, 3650)))
        frm = (f"the task's period ({base:%d-%b-%Y})" if slot_based
               else f"the day this step started ({_xd(base)})")
        return out, (f"{n} calendar day{'' if n == 1 else 's'} after {frm}, "
                     f"{_xat(out.date(), step.get('fixed_time'))}{_xroll(target, out.date(), hol)}")
    if rule == "month_day":
        out = fms_month_day_deadline(period, tv, step.get("fixed_time"), hol)
        try:
            n = int(float(tv or 1))
        except (TypeError, ValueError):
            n = 1
        first = period.replace(day=1)
        last = ((first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)).day
        target = first.replace(day=max(1, min(n, last)))
        return out, (f"day {n} of {period:%b-%Y} (the task's period), "
                     f"{_xat(out.date(), step.get('fixed_time'))}{_xroll(target, out.date(), hol)}")
    if rule == "field_date":
        base = anchor_time or now.date()
        if isinstance(base, datetime):
            base = base.date()
        out = fms_field_date_deadline(base, tv, step.get("fixed_time"), hol)
        try:
            n = int(round(float(tv or 0)))
        except (TypeError, ValueError):
            n = 0
        name = anchor_label or str(step.get("deadline_anchor_step") or "").lstrip("@").replace("_", " ") \
            or "the form date"
        if n < 0:
            return out, f"{-n} day{'' if n == -1 else 's'} before {name} ({_xd(base)})"
        rel = f"{n} working day{'' if n == 1 else 's'} after" if n else "on"
        return out, f"{rel} {name} ({_xd(base)}), {_xat(out.date(), step.get('fixed_time'))}"
    if rule == "after_raise":
        return _explain_working(created_at or now, tv, tu, hol, "after the task was raised", "raised")
    if rule == "after_step":
        anc = str(step.get("deadline_anchor_step") or "").strip()
        if anchor_time:
            return _explain_working(anchor_time, tv, tu, hol, f"after step {anc} was done", f"{anc} done")
        return _explain_working(now, tv, tu, hol, "after this step started", "started")
    return _explain_working(now, tv, tu, hol, "after the previous step", "done")


def fms_deadline_explain(step, now, created_at=None, anchor_time=None, slot=None,
                         holidays=None, stored=None, via_tats=(), rework_tat=None,
                         anchor_label=None):
    """(deadline, "Due <when> — <why>") for a task that entered `step` at
    `now` (the inputs fms_enter_deadline / fms_step_deadline take; via_tats =
    [(tat_value, tat_unit)] of the arrows it may have come along, rework_tat
    = (value, unit) when the step has a rework TAT).  Pure.

    With `stored` (the task's planned_end_time) the explanation whose
    deadline equals it (to the minute) is chosen; none does -> (stored,
    "Due <when> (<rule> <n> <unit>)").  Without it the engine's own order
    is used: arrow TAT, else rework TAT, else the step's rule."""
    hol = fms_holidays() if holidays is None else holidays
    rule = (step.get("deadline_rule") or "after_previous").lower()
    tv, tu = step.get("tat_value"), step.get("tat_unit") or "hours"

    def fallback(when):
        if rule == "month_day":
            tat = f"day {_xnum(tv)}"
        else:
            unit = str(tu or "hours").lower()
            tat = f"{_xnum(tv)} {unit[:-1] if _xnum(tv) == '1' and unit.endswith('s') else unit}"
        return when, f"Due {_xw(when)} (rule: {_RULE_WORDS.get(rule, rule.replace('_', ' '))}, {tat})"

    if now is None:
        return fallback(stored) if isinstance(stored, datetime) else (None, "")
    now = now.replace(microsecond=0)
    cands = []
    for et in via_tats or ():
        try:
            d, why = _explain_working(now, et[0], et[1], hol, "after the previous step", "done")
            cands.append((d, why + " — this route's own TAT"))
        except FmsError:
            pass
    if rework_tat is not None:
        try:
            d, why = _explain_working(now, rework_tat[0], rework_tat[1], hol,
                                      "after it came back for rework", "came back")
            cands.append((d, why + " — the rework TAT"))
        except FmsError:
            pass
    try:
        raw, why = _explain_rule(step, now, created_at, anchor_time, slot, hol, anchor_label)
        final = fms_step_deadline(step, now, created_at=created_at, anchor_time=anchor_time,
                                  holidays=hol, slot=slot)
        if final != raw:
            fd = step.get("floor_month_day")
            why = (f"not before day {_xnum(fd)} of the month for this step "
                   f"(by its own rule, {why}, it would be due {_xw(raw)})")
        cands.append((final, why))
    except FmsError:
        pass
    if isinstance(stored, datetime):
        stored = stored.replace(microsecond=0)
        for d, why in cands:
            if abs(d - stored) <= _EXPLAIN_TOL:
                return stored, f"Due {_xw(stored)} — {why}"
        return fallback(stored)
    if not cands:
        return None, ""
    d, why = cands[0]
    return d, f"Due {_xw(d)} — {why}"


def fms_task_deadline_explain(defn, task, updates, values=None, holidays=None):
    """The explanation line for a task's CURRENT deadline, from its tasks row
    (_norm_task), its task_updates rows (oldest first) and its form values:
    when it entered its step (the last update into it), the arrow it came
    along, the anchor step's completion, the slot.  "" when the task has no
    deadline of its own (closed, waiting, a system step).  Pure but for the
    cached holiday calendar."""
    if not task:
        return ""
    code = str(task.get("current_stage") or "").strip()
    st = (defn.get("steps") or {}).get(code)
    stored = task.get("planned_end_time")
    status = task.get("status")
    if (not st or not isinstance(stored, datetime) or not fms_is_work_step(st)
            or status in fms_done_statuses(defn) or status in (WAITING_STATUS, defn.get("wait_status"))):
        return ""
    entered, frm = None, None
    for u in updates or []:
        to = str(_get(defn, "task_updates", u, "to_stage", u.get("to_stage")) or "").strip()
        at = _get(defn, "task_updates", u, "actual_time")
        if to == code and isinstance(at, datetime) and (entered is None or at >= entered):
            entered = at
            frm = str(_get(defn, "task_updates", u, "from_stage", u.get("from_stage")) or "").strip()
    if entered is None and not updates and isinstance(task.get("created_at"), datetime):
        entered = task["created_at"]             # no history: it entered at raise
    rule = (st.get("deadline_rule") or "after_previous").lower()
    anchor, label = None, None
    if rule == "field_date":
        anchor = fms_field_date_value(defn, st.get("deadline_anchor_step"), task, values)
        key = str(st.get("deadline_anchor_step") or "").lstrip("@")
        label = next((f.get("label") for fs in (defn.get("forms") or {}).values() for f in fs
                      if f.get("field_key") == key and f.get("label")), None)
    elif rule == "after_step" and entered is not None:
        anc = str(st.get("deadline_anchor_step") or "").strip()
        for u in updates or []:
            fr = str(_get(defn, "task_updates", u, "from_stage", u.get("from_stage")) or "").strip()
            at = _get(defn, "task_updates", u, "actual_time")
            if anc and fr == anc and isinstance(at, datetime) and at <= entered + timedelta(seconds=5) \
                    and (anchor is None or at > anchor):
                anchor = at
    via = [(e["tat_value"], e.get("tat_unit") or "hours")
           for e in (defn.get("edges") or {}).get(frm or "", [])
           if e.get("to") == code and e.get("tat_value") is not None]
    rework = ((st["rework_tat_value"], st.get("rework_tat_unit") or "hours")
              if st.get("rework_tat_value") is not None else None)
    slot = fms_task_slot(values, task.get("task_name"), task.get("created_at"))
    try:
        return fms_deadline_explain(st, entered, created_at=task.get("created_at"),
                                    anchor_time=anchor, slot=slot, holidays=holidays,
                                    stored=stored, via_tats=via, rework_tat=rework,
                                    anchor_label=label)[1]
    except Exception:                            # noqa: BLE001 - a hint, never an error
        log.exception("deadline explanation %s #%s", defn.get("fms_key"), task.get("task_id"))
        return ""


def fms_deadline_note(task_db, task_id, stage=None):
    """fms_task_deadline_explain for a task known only by its schema and id
    (the step mails, mailsystem.py): reads the definition the task runs on,
    its row, updates and values.  "" when it is not an engine FMS or anything
    fails."""
    try:
        base = fms_def_for_stage(task_db, stage) if stage else fms_def_by_db(task_db)
        if not base or not (base.get("cols") or {}).get("task_updates"):
            return ""
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                ver = _task_version(cur, base, task_id)
                defn = base if ver in (None, base["version"]) else (fms_def(base["fms_key"], ver) or base)
                task = _fetch_task(cur, defn, task_id, visible_only=False)
                if not task:
                    return ""
                values = _task_values(cur, defn, task_id)
                order = _col(defn, "task_updates", "update_id") or _col(defn, "task_updates", "actual_time")
                cur.execute(f"SELECT * FROM {_qt(defn, 'task_updates')} WHERE `{_tu_key(defn)[0]}` = %s"
                            + (f" ORDER BY `{order}`" if order else ""), (task_id,))
                updates = cur.fetchall()
        finally:
            conn.close()
        return fms_task_deadline_explain(defn, task, updates, values)
    except Exception:                            # noqa: BLE001
        log.exception("deadline note %s #%s", task_db, task_id)
        return ""


# ══════════════════════════════════════════════════════════════════════════
#  COLUMN MAP
# ══════════════════════════════════════════════════════════════════════════

# Engine name -> the column spellings found across the live FMS schemas, in
# preference order.  Counts from information_schema on 2026-11-01.
COLUMN_VARIANTS = {
    "task_id":                ["task_id"],
    "update_id":              ["update_id", "id"],
    "task_name":              ["task_name"],
    "current_stage":          ["current_stage"],
    "from_stage":             ["from_stage"],
    "to_stage":               ["to_stage"],
    "status":                 ["status"],
    "decision":               ["decision"],
    "remark":                 ["remark"],
    "attachment_path":        ["attachment_path"],
    "planned_end_time":       ["planned_end_time"],
    "first_planned_end_time": ["1st_planned_end_time"],
    "actual_time":            ["actual_time"],
    "created_at":             ["created_at"],
    "pool":                   ["emp_id", "emp_code"],
    "actual_doer":            ["actual_emp_id", "actual_emp_code"],
    "created_by":             ["created_emp_id", "created_emp_code"],
    "submit_by":              ["submit_emp_id", "submit_id"],
    "allocate_code":          ["allocate_emp_id", "allocate_emp_code"],
    "project":                ["project"],
    "task_details":           ["task_details"],
    "fms_name":               ["fms_name"],
    "pc_update_stage":        ["pc_update_stage"],
    "location":               ["location"],
    "is_view":                ["is_view"],
    "submit_time":            ["submit_time"],
    "last_submit_time":       ["last_submit_time"],
    "previous_id":            ["previous_id"],
    # Schemas whose row key is not task_id (the parallel schemas: parallel_id)
    # keep the PARENT task's id in another column. Never detected: a stored
    # column_map names it per table, e.g. {"tasks": {"task_id": "parallel_id",
    # "parent_task_id": "task_id"}, "task_updates": {...same...}}.
    "parent_task_id":         [],
    # HOD columns still exist on some schemas but are dead: HOD is always
    # read live via emp_hod(). Detected as null so nothing writes them.
    "hod":                    [],
}
# Roles written to EVERY present spelling (some schemas carry both).
MULTI_COLUMN_ROLES = {"submit_by"}
TABLES = ("tasks", "task_updates", "pc_updates")


def fms_table_map(stored):
    """Pure: {logical table: real table} from a stored column_map's "tables"
    key, e.g. {"tables": {"tasks": "vendor_query_requests", "task_updates":
    "update_query"}} (Alcove Milaap). Opt-in: without it every schema uses
    tasks / task_updates / pc_updates. Only the three logical names count;
    an unsafe name is dropped."""
    raw = stored.get("tables") if isinstance(stored, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {t: str(raw[t]) for t in TABLES if raw.get(t) and _IDENT.match(str(raw[t]))}


def _tbl(defn, table):
    """The real name of logical table `table` in defn's schema."""
    return (defn.get("tables") or {}).get(table) or table


def _qt(defn, table):
    """`<task_db>`.`<real table>` for logical table `table`."""
    return _q(defn["task_db"], _tbl(defn, table))


def detect_column_map_from_columns(cols_by_table):
    """Pure core of fms_detect_column_map: {table: iterable of column names}
    -> {table: {engine_name: column | [columns] | None}}."""
    out = {}
    for table in TABLES:
        present = set(cols_by_table.get(table) or ())
        m = {}
        for name, variants in COLUMN_VARIANTS.items():
            hits = [v for v in variants if v in present]
            if not hits:
                m[name] = None
            elif name in MULTI_COLUMN_ROLES and len(hits) > 1:
                m[name] = hits
            else:
                m[name] = hits[0]
        out[table] = m
    return out


_COLS = {}           # (db, table) -> (fetched_at, {col: maxlen or None})
_COLS_LOCK = threading.Lock()


def _table_columns(cur, db, table, ttl=600):
    key = (db.lower(), table)
    with _COLS_LOCK:
        hit = _COLS.get(key)
        if hit and _time.time() - hit[0] < ttl:
            return hit[1]
    cur.execute("""SELECT COLUMN_NAME AS c, CHARACTER_MAXIMUM_LENGTH AS l
                     FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s""", (db, table))
    cols = {r["c"]: (int(r["l"]) if r["l"] is not None else None) for r in cur.fetchall()}
    with _COLS_LOCK:
        _COLS[key] = (_time.time(), cols)
    return cols


_BLOB_TYPES = ("tinyblob", "blob", "mediumblob", "longblob")
_SEL = {}            # (db, table, alias) -> (fetched_at, select list or None)


def _select_without_blobs(cur, db, table, alias="t", ttl=600):
    """`alias`.* with every BLOB column read as NULL under its own name, same
    order -- or None when the table has no BLOB column (then `alias`.* is
    exactly that). Why (09-Nov-2026): fms_new_vendor_registration_2026 and
    fms_new_contractor_registration_2026 keep 355 old cancelled-cheque scans
    in tasks.cancelled_cheque_blob (156 MB). Nothing shows them (the cheque
    shown is cancelled_cheque_or_passbook_attachment), but every task list
    read them with t.*: ~30 MB per page load across the VPN, ~9 s per load
    and most of the DB server's billed outbound traffic."""
    key = (db.lower(), table, alias)
    with _COLS_LOCK:
        hit = _SEL.get(key)
        if hit and _time.time() - hit[0] < ttl:
            return hit[1]
    cur.execute("""SELECT COLUMN_NAME AS c, DATA_TYPE AS t
                     FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                    ORDER BY ORDINAL_POSITION""", (db, table))
    cols = cur.fetchall()
    sel = None
    if any(str(r["t"]).lower() in _BLOB_TYPES for r in cols):
        sel = ", ".join((f"NULL AS `{r['c']}`" if str(r["t"]).lower() in _BLOB_TYPES
                         else f"{alias}.`{r['c']}`") for r in cols)
    with _COLS_LOCK:
        _SEL[key] = (_time.time(), sel)
    return sel


def fms_detect_column_map(task_db):
    """Build the column_map for a schema from information_schema."""
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cols = {t: _table_columns(cur, task_db, t, ttl=0) for t in TABLES}
    finally:
        conn.close()
    return detect_column_map_from_columns(cols)


def effective_column_map(stored, cols_by_table):
    """Merge a stored column_map over the detected one.

    `stored` may be flat ({"actual_doer": "actual_emp_id", "hod": null}),
    per-table ({"tasks": {...}, "task_updates": {...}}), or both (per-table
    wins).  A stored column the table does not have is ignored for that
    table; an explicit null switches the role off.  Returns
    {table: {engine_name: [columns]}} with only present columns.
    """
    stored = stored if isinstance(stored, dict) else {}
    detected = detect_column_map_from_columns(cols_by_table)
    out = {}
    for table in TABLES:
        present = set(cols_by_table.get(table) or ())
        m = {}
        layers = [detected[table],
                  {k: v for k, v in stored.items() if k not in TABLES and k != "tables"},
                  stored.get(table) if isinstance(stored.get(table), dict) else {}]
        for layer in layers:
            for name, v in layer.items():
                if v is None:
                    m[name] = []
                    continue
                vals = [v] if isinstance(v, str) else list(v or [])
                vals = [c for c in vals if c in present]
                if vals or layer is detected[table]:
                    m[name] = vals
        m["hod"] = []                    # never written, whatever the map says
        out[table] = {k: v for k, v in m.items()}
    return out


def _cols_for(defn, table, name):
    return (defn.get("cmap") or {}).get(table, {}).get(name) or []


def _col(defn, table, name):
    c = _cols_for(defn, table, name)
    return c[0] if c else None


def _get(defn, table, row, name, default=None):
    c = _col(defn, table, name)
    if not c or row is None:
        return default
    v = row.get(c)
    return default if v is None else v


def _assign(defn, table, data, raw=None):
    """[(column, value)] for an INSERT/UPDATE: every engine name in `data`
    expanded to its mapped columns, plus `raw` {column: value} for columns
    that exist; strings truncated to the column's length."""
    sizes = (defn.get("cols") or {}).get(table) or {}
    out, seen = [], set()

    def put(col, val):
        if col in seen or col not in sizes:
            return
        seen.add(col)
        n = sizes.get(col)
        if isinstance(val, str) and n:
            val = val[:n]
        out.append((col, val))

    for name, val in data.items():
        for col in _cols_for(defn, table, name):
            put(col, val)
    for col, val in (raw or {}).items():
        put(col, val)
    return out


def _insert(cur, db, table, pairs):
    cols = ", ".join(f"`{c}`" for c, _ in pairs)
    ph = ", ".join(["%s"] * len(pairs))
    cur.execute(f"INSERT INTO {_q(db, table)} ({cols}) VALUES ({ph})",
                tuple(v for _, v in pairs))
    return cur.lastrowid


def _update_task(cur, defn, task_id, pairs):
    if not pairs:
        return
    sets = ", ".join(f"`{c}` = %s" for c, _ in pairs)
    tid = _col(defn, "tasks", "task_id") or "task_id"
    cur.execute(f"UPDATE {_qt(defn, 'tasks')} SET {sets} WHERE `{tid}` = %s",
                tuple(v for _, v in pairs) + (task_id,))


# ══════════════════════════════════════════════════════════════════════════
#  DEFINITIONS
# ══════════════════════════════════════════════════════════════════════════

_DEF_CACHE = {}          # (key_lower, version or None) -> (at, defn)
_DEF_LOCK = threading.Lock()
DEF_TTL = 60
# Speed (owner, 11-Nov-2026: "make app faster"): a definition is ~8 queries
# + 3 information_schema reads (~0.33 s over the VPN), and the sidebar
# (fms_inject_menus) needs all ~38 published ones - every 60 s one unlucky
# dashboard load paid ~12 s rebuilding them. Now an expired entry is served
# at once and reloaded by one background thread (stale-while-revalidate),
# up to DEF_STALE_MAX old; only a missing / busted / very old entry loads
# in the request. fms_def_bust (publish, retire, designer edits) still drops
# entries immediately, and a reload started before a bust is discarded.
DEF_STALE_MAX = 1800
_DEF_GEN = [0]                     # bumped by every fms_def_bust
_DEF_PENDING = set()               # keys waiting for the background reload
_DEF_WORKER = [None]


def build_definition(def_row, step_rows, decision_rows, edge_rows, field_rows,
                     form_rows=(), cols_by_table=None, version=None, project_doer_rows=()):
    """Pure: assemble the definition dict from raw rows.  Tests feed fake
    rows straight in; fms_def() feeds DB rows."""
    steps, order = {}, []
    for r in sorted(step_rows, key=lambda r: (r.get("sort") or 0, r.get("step_code"))):
        if int(r.get("is_view", 1) or 0) != 1:
            continue
        code = str(r["step_code"]).strip()
        st = dict(r)
        st["step_code"] = code
        st["type"] = (r.get("type") or "process").lower()
        st["decisions"] = []
        st["link_mapping"] = _jload(r.get("link_mapping"), {}) or {}
        st["project_doers"] = {}
        steps[code] = st
        order.append(code)
    for p in project_doer_rows:
        st = steps.get(str(p.get("step_code") or "").strip())
        if st is not None and int(p.get("is_view", 1) or 0) == 1 and p.get("project_name"):
            st["project_doers"][str(p["project_name"]).strip().upper()] = {
                "primary_emp_code": p.get("primary_emp_code"),
                "secondary_emp_codes": p.get("secondary_emp_codes"),
                # doer_rule 'project' (21_project_wise_doer_rule.sql)
                "doer_source": (str(p.get("doer_source") or "").strip().lower()
                                or PD_SOURCE_PERSON),
                "doer_ref": str(p.get("doer_ref") or "").strip() or None}
    for d in sorted(decision_rows, key=lambda d: (d.get("sort") or 0, d.get("label"))):
        st = steps.get(str(d.get("step_code") or "").strip())
        if st is not None:
            dd = dict(d)
            dd["to_step"] = (str(d["to_step"]).strip() or None) if d.get("to_step") else None
            dd["counts_as"] = (d.get("counts_as") or "neutral").lower()
            st["decisions"].append(dd)
    edges = {}
    uses_hod = False
    for e in edge_rows:
        if e.get("is_view") is not None and int(e.get("is_view") or 0) != 1:
            continue
        f = str(e.get("from_step") or "").strip()
        t = str(e.get("to_step") or "").strip()
        if f and t:
            cond = fms_parse_condition(e.get("condition_json"))
            try:
                prio = int(e.get("priority") or 0)
            except (TypeError, ValueError):
                prio = 0
            if cond and _cond_mentions_hod(cond):
                uses_hod = True
            # Arrow TAT (13_budget_actual_features.sql): absent column = None.
            etv = e.get("tat_value")
            try:
                etv = float(etv) if etv not in (None, "") else None
            except (TypeError, ValueError):
                etv = None
            edges.setdefault(f, []).append({"to": t, "branch": str(e.get("branch") or "").strip(),
                                            "cond": cond, "priority": prio, "tat_value": etv,
                                            "tat_unit": (e.get("tat_unit") or "hours") if etv is not None else None})
    forms = {}
    for f in sorted(field_rows, key=lambda f: (f.get("sort") or 0, f.get("field_key"))):
        if int(f.get("is_view", 1) or 0) != 1:
            continue
        ff = dict(f)
        ff["options"] = _jload(f.get("options"), []) or []
        ff["validation"] = _jload(f.get("validation"), {}) or {}
        ff["show_if"] = _jload(f.get("show_if"), None)
        forms.setdefault(int(f["form_id"]), []).append(ff)
    stored_map = _jload(def_row.get("column_map"), {}) or {}
    modes = def_row.get("raise_modes") or "manual"
    if isinstance(modes, str):
        modes = {m.strip() for m in modes.split(",") if m.strip()}
    cols = {t: dict(v) if isinstance(v, dict) else {c: None for c in v}
            for t, v in (cols_by_table or {}).items()}
    tc = _jload(def_row.get("tracker_config"), {}) or {}
    return {
        "fms_id": def_row.get("fms_id"),
        "fms_key": def_row.get("fms_key"),
        "title": def_row.get("title") or def_row.get("fms_key"),
        "menu_group": def_row.get("menu_group"),
        "task_db": def_row.get("task_db"),
        "status": def_row.get("status") or "draft",
        "raise_modes": set(modes),
        "raise_open": int(def_row.get("raise_open") or 0) == 1,
        "raise_form_id": def_row.get("raise_form_id"),
        "tracker_config": tc,
        # tracker_config.project_values: values this FMS may write into
        # tasks.project besides the fms_project names (stream letters 'A'..'H',
        # 'ALL'); empty = the fixed list only (every FMS but the Budget Actual
        # ones).
        "project_values": fms_project_values(tc),
        "version": version if version is not None else def_row.get("current_version"),
        "current_version": def_row.get("current_version"),
        "column_map": stored_map,
        # column_map.tables: real names of tasks / task_updates / pc_updates
        # (empty = the standard names).
        "tables": fms_table_map(stored_map),
        "cols": cols,
        "cmap": effective_column_map(stored_map, cols) if cols else {},
        "steps": steps,
        "order": order,
        "edges": edges,
        "cond_uses_hod": uses_hod,
        # A parent held at a join for linked tasks in another FMS writes
        # wait_status (default Waiting); waiting_statuses lists the legacy
        # statuses rows of the old code sit in while waiting ('Done').
        "wait_status": str(tc.get("wait_status") or WAITING_STATUS)[:30],
        "waiting_statuses": {str(x) for x in (tc.get("waiting_statuses") or []) if str(x).strip()},
        # The FMS whose tasks this schema's parent_task_id column points at
        # (finds the parent of a task raised by the old code, which has no
        # fms_task_value __source).
        "parent_fms": str(tc.get("parent_fms") or "").strip() or None,
        # tracker_config.split_project_from_branch: a split child whose
        # branch arrow is labelled with one of project_values (a stream
        # letter 'A'..'H') gets that value in tasks.project instead of the
        # parent's (one-schema Budget Actual: the month 'ALL', streams A-G).
        "split_project_from_branch": bool(tc.get("split_project_from_branch")),
        # tracker_config.closed_statuses: other spellings of a finished task
        # that rows of the old code carry ('Canceled', one l, still visible):
        # never pending, never actionable (fms_done_statuses). Opt-in.
        "closed_statuses": tuple(str(x).strip() for x in (tc.get("closed_statuses") or [])
                                 if isinstance(tc.get("closed_statuses"), list)
                                 and re.fullmatch(r"[A-Za-z0-9 _-]{1,50}", str(x).strip())),
        "forms": forms,
        "form_names": {int(f["form_id"]): f.get("name") for f in form_rows},
    }


def _load_def(fms_key, version=None):
    return _load_def_deps(fms_key, version)[0]


def _load_def_deps(fms_key, version=None):
    """(definition, deps): deps = (fms_key, fms_id, version, form_ids), the
    rows it was built from (see _def_rows_sig); (None, None) when there is
    no such definition."""
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT * FROM alcovedb_2024.fms_definition
                            WHERE fms_key = %s AND is_view = 1""", (fms_key,))
            d = cur.fetchone()
            if not d:
                return None, None
            ver = version if version is not None else d.get("current_version")
            if ver is None:
                cur.execute("SELECT MAX(version) AS v FROM alcovedb_2024.fms_step WHERE fms_id = %s",
                            (d["fms_id"],))
                ver = (cur.fetchone() or {}).get("v")
            fid = d["fms_id"]
            cur.execute("""SELECT * FROM alcovedb_2024.fms_step
                            WHERE fms_id = %s AND version = %s AND is_view = 1""", (fid, ver))
            steps = cur.fetchall()
            cur.execute("""SELECT * FROM alcovedb_2024.fms_step_decision
                            WHERE fms_id = %s AND version = %s AND is_view = 1""", (fid, ver))
            decs = cur.fetchall()
            cur.execute("""SELECT * FROM alcovedb_2024.fms_edge
                            WHERE fms_id = %s AND version = %s AND is_view = 1""", (fid, ver))
            edges = cur.fetchall()
            try:
                cur.execute("""SELECT * FROM alcovedb_2024.fms_step_project_doer
                                WHERE fms_id = %s AND version = %s AND is_view = 1""", (fid, ver))
                pdoers = cur.fetchall()
            except Exception as exc:          # table not created yet
                log.warning("fms_step_project_doer unreadable (%s)", _errcode(exc))
                pdoers = []
            form_ids = {int(s["form_id"]) for s in steps if s.get("form_id")}
            if d.get("raise_form_id"):
                form_ids.add(int(d["raise_form_id"]))
            fields, forms = [], []
            if form_ids:
                ph = ",".join(["%s"] * len(form_ids))
                cur.execute(f"""SELECT * FROM alcovedb_2024.fms_form_field
                                 WHERE form_id IN ({ph}) AND is_view = 1""", tuple(form_ids))
                fields = cur.fetchall()
                cur.execute(f"""SELECT * FROM alcovedb_2024.fms_form
                                 WHERE form_id IN ({ph}) AND is_view = 1""", tuple(form_ids))
                forms = cur.fetchall()
            cols = {}
            if d.get("task_db") and _IDENT.match(d["task_db"]):
                tmap = fms_table_map(_jload(d.get("column_map"), {}) or {})
                for t in TABLES:
                    cols[t] = _table_columns(cur, d["task_db"], tmap.get(t, t))
    finally:
        conn.close()
    deps = (str(fms_key), fid, ver, tuple(sorted(form_ids)))
    return build_definition(d, steps, decs, edges, fields, forms, cols, version=ver,
                            project_doer_rows=pdoers), deps


def _def_refresher(app):
    """One background thread reloading expired definitions (see DEF_TTL)."""
    with app.app_context():
        _def_refresh_loop()


# Egress (owner, 12-Nov-2026: target 4 GB/day): reloading every definition
# each DEF_TTL in every app process sent ~44 MB/h of the same rows from the
# AWS database to prod, day and night. Now an expired entry is first CHECKED:
# one CHECKSUM TABLE over the 7 definition tables (~7 short rows, shared by
# the whole process for DEF_SUMS_TTL) says whether anything changed at all;
# only if it did does a per-definition checksum (_def_rows_sig, one row per
# table) say whether THIS definition's rows changed - and only a changed one
# is reloaded. Every entry is still fully reloaded after DEF_FULL_RELOAD, for
# task-table columns altered by hand (a new form field changes fms_form_field,
# so that one reloads at once; the designer's own edits also fms_def_bust).
# 6 h: at 30 min the forced reloads alone, ~38 definitions x ~13 app
# processes, would have been half of the old traffic.
DEF_TABLES = ("fms_definition", "fms_step", "fms_step_decision", "fms_edge",
              "fms_step_project_doer", "fms_form", "fms_form_field")
DEF_SUMS_TTL = 30
DEF_FULL_RELOAD = 6 * 3600
_DEF_SUMS = {"at": 0.0, "sums": None}
_DEF_SUMS_LOCK = threading.Lock()
_DEF_COLS = {}                      # table -> [column, ...] (for _def_rows_sig)


def _def_table_sums(fresh=False):
    """{table: checksum} of DEF_TABLES (None when unreadable); one round trip,
    reused for DEF_SUMS_TTL unless fresh."""
    with _DEF_SUMS_LOCK:
        if (not fresh and _DEF_SUMS["sums"] is not None
                and _time.time() - _DEF_SUMS["at"] < DEF_SUMS_TTL):
            return _DEF_SUMS["sums"]
    at = _time.time()
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute("CHECKSUM TABLE " + ", ".join("%s.%s" % (REG, t) for t in DEF_TABLES))
                rows = cur.fetchall()
        finally:
            conn.close()
        sums = {str(r.get("Table") or r.get("table") or ""): r.get("Checksum") for r in rows}
    except Exception as exc:
        log.warning("definition checksum failed (%s)", _errcode(exc))
        return None
    with _DEF_SUMS_LOCK:
        if at >= _DEF_SUMS["at"]:
            _DEF_SUMS.update(at=at, sums=sums)
    return sums


def _def_rows_sig(deps):
    """A checksum of exactly the rows definition `deps` was built from: one
    (count, crc sum, crc xor) row per table, computed in MySQL. fms_step is
    taken over all versions, so a new version shows up too. None on error."""
    fkey, fid, ver, form_ids = deps
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                if not _DEF_COLS:
                    cur.execute("""SELECT TABLE_NAME AS t, COLUMN_NAME AS c
                                     FROM information_schema.COLUMNS
                                    WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN (%s)
                                    ORDER BY TABLE_NAME, ORDINAL_POSITION"""
                                % ("%s", ",".join(["%s"] * len(DEF_TABLES))),
                                (REG,) + DEF_TABLES)
                    cols = {}
                    for r in cur.fetchall():
                        cols.setdefault(r["t"], []).append(r["c"])
                    _DEF_COLS.update(cols)
                where = {
                    "fms_definition": ("(fms_key = %s OR fms_id = %s)", (fkey, fid)),
                    "fms_step": ("fms_id = %s", (fid,)),
                    "fms_step_decision": ("fms_id = %s AND version = %s", (fid, ver)),
                    "fms_edge": ("fms_id = %s AND version = %s", (fid, ver)),
                    "fms_step_project_doer": ("fms_id = %s AND version = %s", (fid, ver)),
                }
                if form_ids:
                    ph = ",".join(["%s"] * len(form_ids))
                    where["fms_form"] = ("form_id IN (%s)" % ph, tuple(form_ids))
                    where["fms_form_field"] = ("form_id IN (%s)" % ph, tuple(form_ids))
                parts, params = [], []
                for t in DEF_TABLES:
                    if t not in where or not _DEF_COLS.get(t):
                        continue
                    row = "CONCAT_WS(0x1f, %s)" % ", ".join(
                        "IFNULL(`%s`, 0x00)" % c.replace("`", "``") for c in _DEF_COLS[t])
                    parts.append("SELECT '%s' AS t, COUNT(*) AS n, SUM(CRC32(%s)) AS s, "
                                 "BIT_XOR(CRC32(%s)) AS x FROM %s.%s WHERE %s"
                                 % (t, row, row, REG, t, where[t][0]))
                    params.extend(where[t][1])
                cur.execute(" UNION ALL ".join(parts), tuple(params))
                return tuple(sorted((r["t"], int(r["n"] or 0), str(r["s"]), str(r["x"]))
                                    for r in cur.fetchall()))
        finally:
            conn.close()
    except Exception as exc:
        log.warning("definition row checksum failed (%s)", _errcode(exc))
        return None


def _def_load_entry(key):
    """Load definition `key` and what is needed to check it later:
    (at, defn, meta). The table checksums are taken BEFORE the load, so a
    change during it is seen by the next check."""
    sums = _def_table_sums(fresh=True)
    defn, deps = _load_def_deps(key[0], key[1])
    sig = _def_rows_sig(deps) if deps else None
    if sig is not None and _def_table_sums(fresh=True) != sums:
        sig = None                      # changed while loading: reload next time
    now = _time.time()
    return (now, defn, {"loaded": now, "deps": deps, "sums": sums, "sig": sig})


def _def_still_current(hit):
    """True when cache entry `hit` can be kept (its rows did not change)."""
    meta = hit[2] if len(hit) > 2 else None
    if not meta or _time.time() - meta["loaded"] >= DEF_FULL_RELOAD:
        return False
    sums = _def_table_sums()
    if sums is None or meta["sums"] is None:
        return False
    if sums == meta["sums"]:
        return True
    if not meta["deps"] or meta["sig"] is None:
        return False
    if _def_rows_sig(meta["deps"]) == meta["sig"]:
        meta["sums"] = sums             # someone else's definition changed
        return True
    return False


def _def_refresh(key):
    """Check (and only if changed, reload) one cached definition."""
    with _DEF_LOCK:
        hit = _DEF_CACHE.get(key)
        gen = _DEF_GEN[0]
    if hit is not None and _def_still_current(hit):
        with _DEF_LOCK:
            if _DEF_GEN[0] == gen and _DEF_CACHE.get(key) is hit:
                _DEF_CACHE[key] = (_time.time(), hit[1], hit[2])
        return
    entry = _def_load_entry(key)
    with _DEF_LOCK:
        if _DEF_GEN[0] == gen:         # no bust while it loaded
            _DEF_CACHE[key] = entry


def _def_refresh_loop():
    while True:
        with _DEF_LOCK:
            if not _DEF_PENDING:
                _DEF_WORKER[0] = None
                return
            key = _DEF_PENDING.pop()
        try:
            _def_refresh(key)
        except Exception as exc:
            log.warning("background reload of %s failed (%s)", key, _errcode(exc))


def fms_def(fms_key, version=None):
    """Definition of `fms_key` at `version` (default: current), fresh for
    DEF_TTL; older (up to DEF_STALE_MAX) it is returned at once and reloaded
    in the background. None when there is no such (visible) definition."""
    key = (str(fms_key or "").lower(), version)
    now = _time.time()
    with _DEF_LOCK:
        hit = _DEF_CACHE.get(key)
        if hit:
            age = now - hit[0]
            if age < DEF_TTL:
                return hit[1]
            if age < DEF_STALE_MAX:
                _DEF_PENDING.add(key)
                if _DEF_WORKER[0] is None:
                    try:
                        app = current_app._get_current_object()
                    except RuntimeError:          # no app here: reload in this call
                        app = None
                    if app is not None:
                        t = threading.Thread(target=_def_refresher, args=(app,),
                                             name="fms-def-refresh", daemon=True)
                        _DEF_WORKER[0] = t
                        t.start()
                return hit[1]
        gen = _DEF_GEN[0]
    entry = _def_load_entry(key)
    with _DEF_LOCK:
        if _DEF_GEN[0] == gen:
            _DEF_CACHE[key] = entry
    return entry[1]


def fms_def_bust(fms_key=None):
    """Forget cached definitions (all of them when fms_key is None)."""
    # a publish / retire / new task_db changes which definition runs where
    _DB_KEYS["at"] = 0.0
    with _DEF_LOCK:
        _DEF_GEN[0] += 1
        if fms_key is None:
            _DEF_CACHE.clear()
            return
        k = str(fms_key).lower()
        for ck in [ck for ck in _DEF_CACHE if ck[0] == k]:
            _DEF_CACHE.pop(ck, None)


_DB_KEYS = {"at": 0.0, "map": {}}
_DB_KEYS_LOCK = threading.Lock()


def _keys_by_db():
    """{task_db (lower case): [fms_key, ...]} for every non-retired definition,
    published first then by fms_id -- the order the per-db queries used.

    ONE query, cached DEF_TTL seconds (07-Nov-2026). fms_def_by_db() is called
    once per pending ROW by the Pending Dashboard and the home dashboard (via
    get_fms_display_name), and it used to open a connection and run a query
    every time: ~5 round trips x every pending task of every engine FMS."""
    now = _time.time()
    with _DB_KEYS_LOCK:
        if now - _DB_KEYS["at"] < DEF_TTL:
            return _DB_KEYS["map"]
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT task_db, fms_key FROM alcovedb_2024.fms_definition
                            WHERE is_view = 1 AND status <> 'retired' AND task_db IS NOT NULL
                            ORDER BY task_db, status = 'published' DESC, fms_id""")
            rows = cur.fetchall()
    finally:
        conn.close()
    m = {}
    for r in rows:
        m.setdefault(str(r["task_db"]).strip().lower(), []).append(r["fms_key"])
    with _DB_KEYS_LOCK:
        _DB_KEYS["map"], _DB_KEYS["at"] = m, now
    return m


def fms_def_by_db(task_db):
    """The (non-retired, preferably published) definition running on task_db."""
    keys = _keys_by_db().get(str(task_db or "").strip().lower())
    return fms_def(keys[0]) if keys else None


# ── Several FMS on one schema, told apart by their step codes ─────────────
#  tracker_config.stage_scope (opt-in): this definition shares its task_db
#  with other definitions (FMS - PREPARATION OF BOQ / ESTIMATION / BOQ FOR IT
#  / BOQ FOR TRIVENI CAM all run on fms_boq_estimation_26, as the old code's
#  three stage-prefix dashboards did).  A row belongs to the definition whose
#  step codes hold its current_stage; tracker_config.scope_stages lists extra
#  codes (old stages no step has any more).  Step codes must not repeat
#  across the definitions of one schema.

def fms_scope_codes(defn):
    """The stage codes whose rows this definition shows, or None (no scope:
    every row of its schema, the default)."""
    tc = (defn or {}).get("tracker_config") or {}
    if not tc.get("stage_scope"):
        return None
    # A plain start step is never a task's stage (every definition has one);
    # a re-entry start (a start step with decisions) is.
    codes = {str(c).strip() for c, s in (defn.get("steps") or {}).items()
             if (s or {}).get("type") != "start" or (s or {}).get("decisions")}
    codes |= {str(c).strip() for c in (tc.get("scope_stages") or []) if str(c).strip()}
    return sorted(c for c in codes if c)


def fms_defs_by_db(task_db):
    """Every non-retired definition running on task_db (published first)."""
    keys = _keys_by_db().get(str(task_db or "").strip().lower(), [])
    out = []
    for k in keys:
        d = fms_def(k)
        if d:
            out.append(d)
    return out


def fms_pick_def_for_stage(defs, stage):
    """Pure: of `defs` (sharing one schema), the one whose scope holds
    `stage`; a definition without stage_scope takes any stage; None when
    none does."""
    stage = str(stage or "").strip()
    for d in defs or []:
        codes = fms_scope_codes(d)
        if codes is not None and stage in codes:
            return d
    return next((d for d in defs or [] if fms_scope_codes(d) is None), None)


def fms_def_for_stage(task_db, stage):
    """The definition on task_db that owns a row at `stage` (or None)."""
    try:
        return fms_pick_def_for_stage(fms_defs_by_db(task_db), stage)
    except Exception:
        log.exception("definition for %s stage %s", task_db, stage)
        return None


def fms_dashboard_key_for(task_db, emp_code):
    """Of the PUBLISHED definitions on task_db, the fms_key whose dashboard
    a person's pending card should open: the stage-scoped definition holding
    most of the open tasks where they are doer / pool (the first one when
    none).  None when task_db has no published definition."""
    defs = [d for d in fms_defs_by_db(task_db) if d.get("status") == "published"]
    if not defs:
        return None
    if len(defs) == 1 or not emp_code:
        return defs[0]["fms_key"]
    best, top = defs[0]["fms_key"], 0
    for d in defs:
        try:
            n = len(_list_tasks(d, "mine", str(emp_code).strip().upper(), limit=500))
        except Exception:
            log.exception("pending count %s", d.get("fms_key"))
            n = 0
        if n > top:
            best, top = d["fms_key"], n
    return best


def fms_list_definitions():
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT fms_key, title, menu_group, task_db, status, current_version
                             FROM alcovedb_2024.fms_definition WHERE is_view = 1
                            ORDER BY menu_group, title""")
            return cur.fetchall()
    finally:
        conn.close()


_MENU_CACHE = {"at": 0.0, "rows": []}


def fms_inject_menus(fixed_menus):
    """Add every PUBLISHED engine FMS to the sidebar under its menu_group
    (default "FMS Engine"). Called at the tail of APP.py's
    _build_fixed_menus(); cached 60 s and silent on a registry outage so the
    sidebar never 500s."""
    try:
        if _time.time() - _MENU_CACHE["at"] > 60:
            _MENU_CACHE["rows"] = [r for r in fms_list_definitions() if r.get("status") == "published"]
            _MENU_CACHE["at"] = _time.time()
        emp = _emp()
        for r in _MENU_CACHE["rows"]:
            try:
                d = fms_def(r["fms_key"])
                if not d or not fms_has_access(d, emp):
                    continue
            except Exception:
                continue
            group = (r.get("menu_group") or "FMS Engine").strip() or "FMS Engine"
            bucket = fixed_menus.setdefault(group, [])
            # names as in the System Team FMS report (fms_menu_names.py); an FMS the
            # report lists as several FMS gets one entry per part (?view=)
            import fms_menu_names
            parts = fms_menu_names.FMS_VIEWS.get(r["fms_key"])
            entries = ([(lbl, url_for("fms_engine.dashboard", fms_key=r["fms_key"], view=vk)) for vk, lbl, _st in parts]
                       if parts else
                       [(fms_menu_names.menu_label(r["fms_key"], (r.get("title") or r["fms_key"]).strip()),
                         url_for("fms_engine.dashboard", fms_key=r["fms_key"]))])
            for label, link in entries:
                if not any(str(e[0]).strip().lower() == label.lower() for e in bucket):
                    bucket.append((label, link))
    except Exception:
        pass
    return fixed_menus


# ══════════════════════════════════════════════════════════════════════════
#  NEXT-STEP RESOLUTION  (pure)
# ══════════════════════════════════════════════════════════════════════════

# ── conditional routing (sql/fms_engine/09_edge_conditions.sql) ─────────────
#
# An fms_edge row may carry condition_json + priority.  Leaving step X along
# branch B (a decision label, or '' for a start / process / auto / link /
# join step) the engine takes the first visible edge X->? with branch B
# (case-insensitive) whose condition matches the task, lowest priority
# first; when none matches it takes the default: the unconditioned edge with
# that branch, or for a decision the fms_step_decision.to_step.
#
# Condition keys (all given keys must hold; an unknown key never matches):
#   raiser_in / raiser_not_in   [codes]  'HOD' = any active HOD (ctx["hods"])
#   returned_from               [step codes]  vs the task's from_stage
#   project_in                  [project names]
#   field                       {"key", "in"|"eq"|"not_in"} (or a list of them)
#   any                         [conditions]  at least one holds
#   source_in                   [fms_keys]    the task was handed over by one of
#                                             these FMS (fms_task_value __source
#                                             "<fms_key>#<id>"); "" = not handed over

COND_KEYS = ("raiser_in", "raiser_not_in", "returned_from", "project_in", "field", "any",
             "raiser_map", "map_empty", "source_in")
FIELD_OPS = ("in", "eq", "not_in")


def fms_parse_condition(v):
    """condition_json (dict / JSON text / None) -> dict, or None for "no
    condition".  Unreadable text becomes {"__invalid": text}, which never
    matches (a broken condition must not turn its arrow into a default)."""
    if v is None or v == "" or v == {}:
        return None
    if isinstance(v, (bytes, bytearray)):
        v = v.decode("utf-8", "replace")
    if isinstance(v, str):
        s = v.strip()
        if not s or s.lower() == "null":
            return None
        try:
            v = json.loads(s)
        except ValueError:
            return {"__invalid": s[:200]}
    if v is None or v == {}:
        return None
    if not isinstance(v, dict):
        return {"__invalid": str(v)[:200]}
    return v


def _cond_list(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple, set)):
        return [x for x in v if x is not None and str(x).strip() != ""]
    return [v] if str(v).strip() != "" else []


def _cond_mentions_hod(cond):
    if not isinstance(cond, dict):
        return False
    for k in ("raiser_in", "raiser_not_in"):
        if any(str(x).strip().upper() == "HOD" for x in _cond_list(cond.get(k))):
            return True
    return any(_cond_mentions_hod(c) for c in _cond_list(cond.get("any")) if isinstance(c, dict))


def fms_route_context(raiser=None, from_stage=None, project=None, values=None, hods=None,
                      maps=None, source=None):
    """Pure: the task facts a condition is checked against.  `maps` =
    {doer map name: code it gives for this task} (raiser_map, raise_when);
    `source` = the task's __source ("<fms_key>#<id>" when another FMS handed
    it over; "@sim" in the designer's simulator = any FMS)."""
    return {"raiser": str(raiser or "").strip().upper(),
            "source": str(source or "").strip(),
            "from_stage": str(from_stage or "").strip(),
            "project": str(project or "").strip(),
            "values": dict(values or {}),
            "hods": {str(h).strip().upper() for h in (hods or ())},
            "maps": {str(k): str(v or "").strip().upper() for k, v in (maps or {}).items()}}


def _lowset(xs):
    return {str(x).strip().lower() for x in xs}


def _ctx_value(values, key):
    if key in values:
        return values[key]
    low = str(key).lower()
    for k, v in values.items():
        if str(k).lower() == low:
            return v
    return None


def _field_holds(spec, values):
    if not isinstance(spec, dict) or not str(spec.get("key") or "").strip():
        return False
    ops = [o for o in FIELD_OPS if o in spec]
    if not ops:
        return False
    raw = _ctx_value(values, str(spec["key"]).strip())
    whole = "" if raw is None else str(raw).strip().lower()
    # A multiselect answer is comma-joined: any of its parts counts for in / not_in.
    parts = ({whole} | {p.strip() for p in whole.split(",") if p.strip()}) if whole else set()
    for op in ops:
        if op == "eq":
            want = spec["eq"]
            if isinstance(want, (list, tuple)):
                want = want[0] if want else ""
            if whole != str("" if want is None else want).strip().lower():
                return False
        elif op == "in":
            if not (parts & _lowset(_cond_list(spec["in"]))):
                return False
        elif op == "not_in":
            if parts & _lowset(_cond_list(spec["not_in"])):
                return False
    return True


def fms_condition_matches(cond, ctx):
    """Pure: does `cond` (a parsed condition dict) hold for `ctx`
    (fms_route_context)?  None / {} -> True (no condition)."""
    if not cond:
        return True
    if not isinstance(cond, dict) or ctx is None:
        return False
    raiser = str(ctx.get("raiser") or "").upper()
    hods = ctx.get("hods") or set()

    def raiser_in(lst):
        codes = {str(x).strip().upper() for x in _cond_list(lst)}
        return bool(raiser) and (raiser in codes or ("HOD" in codes and raiser in hods))

    for k, v in cond.items():
        if k == "raiser_in":
            if not raiser_in(v):
                return False
        elif k == "raiser_not_in":
            if raiser_in(v):
                return False
        elif k == "returned_from":
            if str(ctx.get("from_stage") or "").strip().lower() not in _lowset(_cond_list(v)):
                return False
        elif k == "project_in":
            if str(ctx.get("project") or "").strip().lower() not in _lowset(_cond_list(v)):
                return False
        elif k == "field":
            specs = v if isinstance(v, list) else [v]
            if not specs or not all(_field_holds(s, ctx.get("values") or {}) for s in specs):
                return False
        elif k == "any":
            subs = [c for c in _cond_list(v) if isinstance(c, dict)]
            if not any(fms_condition_matches(c, ctx) for c in subs):
                return False
        elif k == "raiser_map":
            # the raiser is the code the doer map gives for this task (only
            # where the caller resolved that map: tracker_config.raise_when)
            want = (ctx.get("maps") or {}).get(str(v).strip()) or ""
            if not raiser or raiser != want:
                return False
        elif k == "map_empty":
            # the doer map names nobody for this task (no row, the project is
            # not in the list, or the row's code is empty / NA) - e.g. New
            # Task Creation: a departmental HOD raises where no Proposer is set
            if str((ctx.get("maps") or {}).get(str(v).strip()) or "").strip():
                return False
        elif k == "source_in":
            src = fms_source_key(ctx.get("source"))
            want = _lowset(_cond_list(v) or [""])
            if str(ctx.get("source") or "") == "@sim":
                if not (want - {""}):
                    return False
            elif src.lower() not in want:
                return False
        else:
            return False                      # unknown key / __invalid: never matches
    return True


def fms_condition_errors(cond):
    """Pure: what is wrong with a condition dict ([] when fine) — for the designer."""
    errs = []
    if cond is None:
        return errs
    if not isinstance(cond, dict):
        return ["the condition must be a JSON object"]
    if "__invalid" in cond:
        return ["the condition is not valid JSON"]
    for k, v in cond.items():
        if k not in COND_KEYS:
            errs.append(f"unknown condition key “{k}”")
        elif k in ("raiser_in", "raiser_not_in", "returned_from", "project_in"):
            if not _cond_list(v):
                errs.append(f"“{k}” needs at least one value")
        elif k == "raiser_map":
            if not isinstance(v, str) or not v.strip():
                errs.append("“raiser_map” needs the name of a doer map")
        elif k == "map_empty":
            if not isinstance(v, str) or not v.strip():
                errs.append("“map_empty” needs the name of a doer map")
        elif k == "source_in":
            if not isinstance(v, (list, tuple, str)):
                errs.append("“source_in” needs a list of FMS keys")
        elif k == "field":
            specs = v if isinstance(v, list) else [v]
            if not specs:
                errs.append("“field” needs a key")
            for s in specs:
                if not isinstance(s, dict) or not str(s.get("key") or "").strip():
                    errs.append("“field” needs a key")
                elif not any(o in s for o in FIELD_OPS):
                    errs.append("“field” needs in, eq or not_in")
        elif k == "any":
            subs = _cond_list(v)
            if not subs or not all(isinstance(c, dict) for c in subs):
                errs.append("“any” needs a list of conditions")
            for c in subs:
                if isinstance(c, dict):
                    errs += fms_condition_errors(c)
    return errs


def fms_condition_summary(cond):
    """Pure: a short human text of a condition (canvas labels)."""
    if not cond:
        return ""
    if not isinstance(cond, dict) or "__invalid" in cond:
        return "invalid condition"
    bits = []
    for k, v in cond.items():
        vals = ", ".join("All active HODs" if str(x).upper() == "HOD" else str(x) for x in _cond_list(v)) \
            if k not in ("field", "any") else ""
        if k == "raiser_in":
            bits.append(f"raiser in {vals}")
        elif k == "raiser_not_in":
            bits.append(f"raiser not in {vals}")
        elif k == "returned_from":
            bits.append(f"returned from {vals}")
        elif k == "project_in":
            bits.append(f"project in {vals}")
        elif k == "field":
            for s in (v if isinstance(v, list) else [v]):
                if isinstance(s, dict):
                    for op in FIELD_OPS:
                        if op in s:
                            w = s[op]
                            w = ", ".join(str(x) for x in w) if isinstance(w, (list, tuple)) else str(w)
                            bits.append(f"{s.get('key')} {op.replace('_', ' ')} {w}")
        elif k == "any":
            bits.append("(" + " or ".join(fms_condition_summary(c) for c in _cond_list(v)) + ")")
        elif k == "raiser_map":
            bits.append(f"raiser is the {v} of the map")
        elif k == "map_empty":
            bits.append(f"the map names no {v}")
        elif k == "source_in":
            bits.append(f"handed over by {vals or 'no FMS'}")
        else:
            bits.append(f"{k}?")
    return " and ".join(bits)


def _conditional_next(defn, code, branch, ctx):
    """Target of the first matching conditional edge code->? along `branch`
    (lowest priority first), or None.  No ctx -> None (defaults only)."""
    if ctx is None:
        return None
    want = str(branch or "").strip().lower()
    cands = [e for e in defn["edges"].get(code, [])
             if e.get("cond") and e["branch"].lower() == want]
    for e in sorted(cands, key=lambda e: e.get("priority") or 0):
        if fms_condition_matches(e["cond"], ctx):
            return e["to"]
    return None


def _plain_edges(defn, code):
    return [e for e in defn["edges"].get(code, []) if not e.get("cond")]


def fms_step_options(defn, step_code):
    """Decision choices for a step: its fms_step_decision rows, else the
    labelled branches of its outgoing (unconditioned) edges.  [] for a
    plain process step."""
    st = defn["steps"].get(step_code) or {}
    if st.get("decisions"):
        return [dict(d) for d in st["decisions"]]
    out = []
    for e in _plain_edges(defn, step_code):
        if e["branch"]:
            low = e["branch"].lower()
            out.append({"label": e["branch"], "to_step": e["to"],
                        "counts_as": {"yes": "yes", "no": "no", "cancel": "cancel"}.get(low, "neutral"),
                        "needs_remark": 0, "needs_attachment": 0})
    return out


def fms_blame_step(defn, step_code, came_from=None, sent_to=None):
    """The step whose doer a "No" at `step_code` counts against (Quality):
    quality_blame_step as written, or
      '@from'   -> `came_from`, the step the task left to enter step_code
                   (task_updates: from_stage of the row that entered it);
      '@target' -> `sent_to`, the step the "No" sends the task to.
    None when the step blames nobody (or the special cannot be resolved)."""
    q = str(((defn.get("steps") or {}).get(step_code) or {}).get("quality_blame_step") or "").strip()
    if not q:
        return None
    low = q.lower()
    if low == "@from":
        return str(came_from).strip() or None if came_from else None
    if low == "@target":
        return str(sent_to).strip() or None if sent_to else None
    return q


def _default_next(defn, code, ctx=None):
    """The successor of `code` along its unlabelled way out (None = end of
    flow): a matching conditional edge first (when ctx is given), else the
    single unconditioned edge."""
    hit = _conditional_next(defn, code, "", ctx)
    if hit:
        return hit
    outs = _plain_edges(defn, code)
    plain = [e for e in outs if not e["branch"]]
    if len(plain) == 1:
        return plain[0]["to"]
    if not plain and len(outs) == 1:
        return outs[0]["to"]
    if len(plain) > 1 or len(outs) > 1:
        st = defn["steps"].get(code) or {}
        if st.get("type") == "split":
            return None
        raise FmsError(f"Step {code} has {len(outs)} ways out and no decision chooses between them.")
    if not defn["edges"]:
        # A definition with no edges at all runs in sort order.
        order = defn["order"]
        if code in order:
            i = order.index(code)
            return order[i + 1] if i + 1 < len(order) else None
    return None


def _find_join(defn, split_code):
    seen, queue = {split_code}, [e["to"] for e in defn["edges"].get(split_code, [])]
    while queue:
        c = queue.pop(0)
        if c in seen:
            continue
        seen.add(c)
        st = defn["steps"].get(c)
        if st and st["type"] == "join":
            return c
        queue += [e["to"] for e in defn["edges"].get(c, [])]
    raise FmsError(f"Split {split_code} has no join step downstream.")


# ── cross-FMS hand-off / return (docs/FMS_ENGINE_DESIGN.md §10) ─────────
#
# Three opt-in kinds of LINK step, told apart by link_mapping "__kind"
# (no new column, no new ENUM value: a link step stays type 'link'):
#
#   "handoff"   hand the task to ANOTHER EXISTING FMS (link_fms_key) at a
#               chosen step: "__entry" = "P2" or [{"when": {condition},
#               "step": "A1"}, {"step": "P2"}] (first match; a row without
#               "when" is the default; the condition is checked against the
#               SOURCE task).  "__wait": true = the source task waits at
#               this step (status Waiting, nobody assigned) until the target
#               sends it back (a "return" node) or finishes:
#               "__on_finish" / "__on_cancel" = "continue" (default: along
#               this step's own arrow out) | "end" | "cancel".
#               "__reuse": true = a later hand-off of the same source task
#               re-opens the target task it returned (same task id) at the
#               entry step instead of raising a new one.
#   "return"    in the TARGET FMS: reached along an arrow (e.g. P2 "No"),
#               sends the task back to the FMS that handed it over
#               (link_fms_key = that FMS, "" = whichever did): the waiting
#               source task is moved to "__return_to" (a step of the source;
#               empty = where the source's "return_in" node for this FMS
#               points), carrying the mapped fields ("<source field>":
#               "<target key>" | "=literal") and "__carry" remark /
#               attachment.  "__then": "complete" (default: the target task
#               ends, Completed) | "returned" (ends, status Returned) |
#               "continue" (goes on along the node's arrow out).  A task
#               that was not handed over by that FMS passes the node by.
#   "return_in" in the SOURCE FMS: drawing + routing aid only - "Return from
#               <target FMS> step <__from_step>", with one arrow into the
#               step a return lands on.  Never reached by the flow.
#
# "__note" (any kind): the "(Note: ...)" text the printed chart writes in
# the circle.  Plain link steps (no __kind) keep working as before; "__entry"
# and "__wait" work on them too.

XFMS_KINDS = ("handoff", "return", "return_in")
XFMS_MARKS = ("__waiting", "__linked", "__source", "__returned_from", "__return")
XFMS_END = ("continue", "end", "cancel")
RETURN_THEN = ("complete", "returned", "continue")
_FMS_PREFIX = re.compile(r"^\s*FMS\s*[-–—:]\s*", re.I)


def fms_source_key(source):
    """'boq#12' -> 'boq'; anything else -> ''."""
    m = _SOURCE_RE.match(str(source or "").strip())
    return m.group(1) if m else ""


def fms_xfms_kind(step):
    """'handoff' | 'return' | 'return_in' | None for a step (link steps only).
    A link without "__kind" that names "__entry" or "__wait" is a hand-off."""
    if not step or step.get("type") != "link":
        return None
    lm = step.get("link_mapping") or {}
    if not isinstance(lm, dict):
        return None
    k = str(lm.get("__kind") or "").strip().lower()
    if k in XFMS_KINDS:
        return k
    if lm.get("__entry") not in (None, "", []) or lm.get("__wait"):
        return "handoff"
    return None


def fms_link_waits(step):
    """A hand-off whose source task waits for the target's return."""
    return fms_xfms_kind(step) == "handoff" and bool((step.get("link_mapping") or {}).get("__wait"))


def fms_entry_rules(mapping):
    """link_mapping "__entry" as [{"when": cond|None, "step": code}]."""
    e = (mapping or {}).get("__entry") if isinstance(mapping, dict) else None
    if e in (None, "", []):
        return []
    if isinstance(e, str):
        return [{"when": None, "step": e.strip()}]
    out = []
    for r in e if isinstance(e, list) else [e]:
        if isinstance(r, str):
            out.append({"when": None, "step": r.strip()})
        elif isinstance(r, dict):
            out.append({"when": fms_parse_condition(r.get("when")),
                        "step": str(r.get("step") or "").strip()})
    return out


def fms_entry_step(mapping, ctx):
    """Pure: the target step a hand-off enters for this source task (ctx =
    fms_route_context of the SOURCE task), or None = the target's first step.
    Conditional rows first in their order, then the default row."""
    rules = fms_entry_rules(mapping)
    for r in rules:
        if r["when"] and r["step"] and fms_condition_matches(r["when"], ctx):
            return r["step"]
    return next((r["step"] for r in rules if not r["when"] and r["step"]), None)


def fms_xfms_end(mapping, key):
    """__on_finish / __on_cancel of a waiting hand-off: continue | end | cancel."""
    v = str((mapping or {}).get(key) or "continue").strip().lower()
    return v if v in XFMS_END else "continue"


def fms_return_then(mapping):
    v = str((mapping or {}).get("__then") or "complete").strip().lower()
    return v if v in RETURN_THEN else "complete"


def fms_return_applies(step, ctx):
    """Does a return node send THIS task back?  Only a task some FMS handed
    over (ctx source "<key>#<id>", or the simulator's "@sim"), and - when the
    node names its FMS - that FMS."""
    src = str((ctx or {}).get("source") or "").strip()
    if src == "@sim":
        return True
    key = fms_source_key(src)
    if not key:
        return False
    want = str((step or {}).get("link_fms_key") or "").strip().lower()
    return not want or want == key.lower()


def fms_legacy_rules(mapping):
    """A return node's "__legacy" as [{"when": cond|None, "fms", "step"}]."""
    e = (mapping or {}).get("__legacy") if isinstance(mapping, dict) else None
    if not e:
        return []
    out = []
    for r in e if isinstance(e, list) else [e]:
        if isinstance(r, dict) and str(r.get("step") or "").strip() and str(r.get("fms") or "").strip():
            out.append({"when": fms_parse_condition(r.get("when")),
                        "fms": str(r["fms"]).strip(), "step": str(r["step"]).strip()})
    return out


def fms_legacy_target(mapping, ctx):
    """Pure: where a return node sends a task NOT handed over by another FMS
    (a row of the old code that ran the whole chain on one tasks row, e.g. a
    BOQ row that reached Estimation P2 before the cut-over): opt-in
    link_mapping "__legacy" = [{"when": cond, "fms": key, "step": code}, ...,
    {"fms": key, "step": code}] - first matching row, the one without "when"
    is the default.  {"fms", "step"} or None (node passed by, as before)."""
    rules = fms_legacy_rules(mapping)
    for r in rules:
        if r["when"] and fms_condition_matches(r["when"], ctx):
            return {"fms": r["fms"], "step": r["step"]}
    return next(({"fms": r["fms"], "step": r["step"]} for r in rules if not r["when"]), None)


def fms_fms_name(title):
    """'FMS - Estimation' -> 'ESTIMATION' (circle text)."""
    return _FMS_PREFIX.sub("", str(title or "")).strip().upper()


def fms_xfms_text(step, other_title=None, entry=None):
    """The words of a hand-off / return circle (printed chart):
    'ESTIMATION Step P2', 'Return to BOQ Step P6', 'Return from ESTIMATION
    Step P2'.  `other_title` = the other FMS's title (else its key)."""
    kind = fms_xfms_kind(step)
    lm = (step or {}).get("link_mapping") or {}
    name = fms_fms_name(other_title or (step or {}).get("link_fms_key") or "?")
    if kind == "return":
        to = str(lm.get("__return_to") or "").strip()
        return f"Return to {name}" + (f" Step {to}" if to else "")
    if kind == "return_in":
        frm = str(lm.get("__from_step") or "").strip()
        return f"Return from {name}" + (f" Step {frm}" if frm else "")
    if entry is None:
        rules = fms_entry_rules(lm)
        entry = next((r["step"] for r in rules if not r["when"] and r["step"]), None) \
            or next((r["step"] for r in rules if r["step"]), None)
    return name + (f" Step {entry}" if entry else "")


def fms_link_awaits(step):
    """True when a link step's hand-off is awaited: link_mapping "__await"."""
    lm = (step or {}).get("link_mapping") or {}
    return (step or {}).get("type") == "link" and bool(lm.get("__await"))


def _walk(defn, code, is_child, links=None, seen=None, ctx=None, via=None):
    """Follow the flow from `code` until a step a person must act on.

    Returns a plan: {"kind": "move"|"end"|"split"|"join"|"await", "to":
    code|None, "links": [link step codes passed], "branches": [...], "join":
    code, "via": (from_step, branch) of the arrow that entered "to"}.
    start / auto / link steps are passed through; a stop step ends the flow;
    a join ends a child's branch.  A non-child passes a join, unless it
    passed an awaited link step (link_mapping "__await") on the way: then it
    waits there (kind "await") until the tasks those links raised in the
    other FMS are finished (_await_check).
    `ctx` (fms_route_context) picks conditional edges; None = defaults only.
    `via` = (from_step, branch) of the arrow into `code` (arrow TAT)."""
    links = [] if links is None else links
    seen = set() if seen is None else seen
    for _ in range(500):
        if code is None:
            return {"kind": "end", "to": None, "links": links, "via": via}
        if code in seen:
            raise FmsError(f"The flow loops through {code} without any step to act on.")
        seen.add(code)
        st = defn["steps"].get(code)
        if not st:
            raise FmsError(f"Step {code} is not in this FMS version.")
        t = st["type"]
        if t == "stop":
            return {"kind": "end", "to": code, "links": links, "via": via}
        if via is not None and fms_is_reentry_start(st):
            # sent back to the raise step (e.g. a "No" -> P1): the raiser acts on it
            return {"kind": "move", "to": code, "links": links, "via": via}
        if t in ("start", "auto"):
            code, via = _default_next(defn, code, ctx), (code, "")
            continue
        if t == "link":
            kind = fms_xfms_kind(st)
            if kind == "return_in":
                # never entered by the flow; walked through if it is
                code, via = _default_next(defn, code, ctx), (code, "")
                continue
            if kind == "return":
                if not fms_return_applies(st, ctx):
                    leg = fms_legacy_target(st.get("link_mapping"), ctx)
                    if leg:
                        # a task of the old single-row code (never handed
                        # over): the same row moves into that step of the
                        # other definition on this schema (__legacy).
                        return {"kind": "legacy", "to": leg["step"], "fms": leg["fms"],
                                "links": links, "via": via}
                    # not handed over by that FMS: the node is passed by
                    code, via = _default_next(defn, code, ctx), (code, "")
                    continue
                links.append(code)
                then = fms_return_then(st.get("link_mapping"))
                if then == "continue":
                    code, via = _default_next(defn, code, ctx), (code, "")
                    continue
                return {"kind": "end", "to": code, "links": links, "via": via,
                        "status": RETURNED_STATUS if then == "returned" else "Completed"}
            links.append(code)
            if fms_link_waits(st):
                # handed over; this task waits here for the target's return
                return {"kind": "handoff", "to": code, "links": links, "via": via}
            code, via = _default_next(defn, code, ctx), (code, "")
            continue
        if t == "join":
            if is_child:
                return {"kind": "join", "to": code, "links": links, "via": via}
            if any(fms_link_awaits(defn["steps"].get(c)) for c in links):
                return {"kind": "await", "to": code, "links": links, "via": via}
            code, via = _default_next(defn, code, ctx), (code, "")
            continue
        if t == "split":
            if is_child:
                raise FmsError(f"Nested split at {code} is not supported.")
            join = _find_join(defn, code)
            branches = []
            for e in defn["edges"].get(code, []):
                b = _walk(defn, e["to"], True, [], set(seen), ctx, via=(code, e["branch"]))
                if b["kind"] != "move":
                    raise FmsError(f"Branch {e['to']} of split {code} has no step to act on.")
                b["branch"] = e["branch"]
                branches.append(b)
            if not branches:
                raise FmsError(f"Split {code} has no branches.")
            return {"kind": "split", "to": code, "join": join, "branches": branches,
                    "links": links, "via": via}
        return {"kind": "move", "to": code, "links": links, "via": via}
    raise FmsError("Flow walk did not terminate.")


def fms_is_reentry_start(step):
    """A start step with decisions of its own (fms_step_decision rows) is the
    raise step that a later step can send the task back to: at raise it is
    passed through as every start step; entered along an arrow it is a work
    step whose doer (doer_rule, usually 'raiser') acts on it with those
    decisions (opt-in; New Task Creation P2 'No' -> P1)."""
    return bool(step) and step.get("type") == "start" and bool(step.get("decisions"))


def fms_is_work_step(step):
    """A step a person acts on: process / decision / form, or a re-entry start."""
    return bool(step) and (step.get("type") in WORK_TYPES or fms_is_reentry_start(step))


def fms_first_step(defn, ctx=None):
    """Plan for a freshly raised task: from the start step (or the first step
    by sort) to the first step someone acts on.  `ctx` = fms_route_context
    of the new task (raiser, project, raise-form values)."""
    starts = [c for c in defn["order"] if defn["steps"][c]["type"] == "start"]
    if starts:
        return _walk(defn, starts[0], False, ctx=ctx)
    # (a definition without a start step begins at its first step by sort)
    if not defn["order"]:
        raise FmsError("This FMS has no steps.")
    return _walk(defn, defn["order"][0], False, ctx=ctx)


def fms_next_step(defn, step_code, decision=None, is_child=False, ctx=None):
    """Plan for submitting `step_code` with `decision`.

    Adds "decision" (the canonical label or None) and "counts_as" to the
    _walk plan; kind "cancel" when the chosen decision counts as cancel.
    A decision step requires one of its labels; a process step takes none
    (a decision posted to a process step without options is ignored).
    `ctx` (fms_route_context of the task) picks conditional edges; without
    it every step goes to its default target."""
    st = defn["steps"].get(step_code)
    if not st:
        raise FmsError(f"Step {step_code} is not in this FMS version.")
    opts = fms_step_options(defn, step_code)
    chosen = None
    if opts and decision:
        want = str(decision).strip().lower()
        chosen = next((o for o in opts if str(o["label"]).strip().lower() == want), None)
        if not chosen:
            raise FmsError(f"“{decision}” is not a decision of step {step_code}. "
                           f"Choose one of: {', '.join(o['label'] for o in opts)}.")
    elif opts and st["type"] == "decision":
        raise FmsError(f"Step {step_code} needs a decision: "
                       f"{', '.join(o['label'] for o in opts)}.")
    if chosen:
        if chosen["counts_as"] == "cancel":
            return {"kind": "cancel", "to": None, "links": [], "decision": chosen["label"],
                    "counts_as": "cancel", "option": chosen}
        target = _conditional_next(defn, step_code, chosen["label"], ctx) or chosen.get("to_step")
        plan = _walk(defn, target, is_child, ctx=ctx, via=(step_code, chosen["label"]))
        plan.update(decision=chosen["label"], counts_as=chosen["counts_as"], option=chosen)
        return plan
    plan = _walk(defn, _default_next(defn, step_code, ctx), is_child, seen={step_code}, ctx=ctx,
                 via=(step_code, ""))
    plan.update(decision=None, counts_as=None, option=None)
    return plan


def fms_multi_split(value, options=None):
    """Pure: (chosen, unknown) of a multiselect answer stored comma-joined.
    An option that itself holds commas ('Nut, Bolt & Washer - GI') stays
    whole when `options` lists it: at each position the longest run of
    comma parts that is an option wins; a part no option covers is
    reported unknown.  Without commas inside options this is a plain split."""
    parts = str(value or "").split(",")
    opts = {str(o).strip() for o in options or []}
    chosen, bad, i = [], [], 0
    while i < len(parts):
        if not parts[i].strip():
            i += 1
            continue
        for j in range(len(parts), i, -1):
            cand = ",".join(parts[i:j]).strip()
            if cand in opts:
                chosen.append(cand)
                i = j
                break
        else:
            chosen.append(parts[i].strip())
            bad.append(parts[i].strip())
            i += 1
    return chosen, bad


def fms_validate_values(fields, values, files=None, projects=None):
    """Required / type checks for a form's answers.  [] when fine.

    A 'project' field must be one of `projects` (fms_project rows or names;
    None/empty rejects every value); its value in `values` is rewritten to
    the canonical spelling."""
    values, files = values if values is not None else {}, files or {}
    errs = []
    for f in fields or []:
        key = f["field_key"]
        cond = f.get("show_if")
        if isinstance(cond, dict) and cond.get("field"):
            have = str(values.get(cond["field"]) or "")
            if "equals" in cond and have != str(cond["equals"]):
                continue
            if "in" in cond and have not in [str(x) for x in cond["in"] or []]:
                continue
        v = values.get(key)
        empty = (v is None or str(v).strip() == "") and not files.get(key)
        if int(f.get("required") or 0) and empty:
            if f.get("type") == "consent":     # its label is the whole message
                opts = f.get("options") if isinstance(f.get("options"), list) else []
                errs.append(f"Tick “{opts[0] if opts else 'I agree'}” to continue.")
            else:
                errs.append(f"{f.get('label') or key} is required.")
            continue
        if empty:
            continue
        t = f.get("type")
        sv = str(v).strip() if v is not None else ""
        try:
            if t in ("number", "amount") and sv:
                float(sv.replace(",", ""))
            elif t == "date" and sv:
                datetime.strptime(sv[:10], "%Y-%m-%d")
            elif t == "datetime" and sv:
                datetime.strptime(sv[:16].replace("T", " "), "%Y-%m-%d %H:%M")
        except ValueError:
            errs.append(f"{f.get('label') or key}: “{sv}” is not a valid {t}.")
            continue
        # (map-driven options {"map": ...} are resolved by the caller; a
        # dict left here is not a list of choices and checks nothing)
        raw_opts = f.get("options") if isinstance(f.get("options"), list) else []
        opts = [str(o.get("value", o.get("label")) if isinstance(o, dict) else o)
                for o in raw_opts]
        if t == "select" and opts and sv not in opts:
            errs.append(f"{f.get('label') or key}: choose one of the listed options.")
        if t == "multiselect" and opts:
            bad = fms_multi_split(sv, opts)[1]
            if bad:
                errs.append(f"{f.get('label') or key}: {', '.join(bad)} not allowed.")
        if t == "project":
            canon = fms_canonical_project(sv, projects or [])
            if not canon:
                errs.append(f"{f.get('label') or key}: “{sv}” is not a listed project.")
                continue
            # A project field's options narrow the fixed list to a subset.
            if opts and canon.strip().upper() not in {o.strip().upper() for o in opts}:
                errs.append(f"{f.get('label') or key}: “{canon}” is not one of this form's projects.")
                continue
            values[key] = canon
        if t == "consent" and sv != "Yes":
            errs.append(f"{f.get('label') or key}: tick the box to agree.")
            continue
        if t == "yesno" and sv not in ("Yes", "No"):
            errs.append(f"{f.get('label') or key}: answer Yes or No.")
        val = f.get("validation") or {}
        if t in ("number", "amount") and sv:
            n = float(sv.replace(",", ""))
            if val.get("min") is not None and n < float(val["min"]):
                errs.append(f"{f.get('label') or key} must be at least {val['min']}.")
            if val.get("max") is not None and n > float(val["max"]):
                errs.append(f"{f.get('label') or key} must be at most {val['max']}.")
        if val.get("regex") and sv and not re.fullmatch(val["regex"], sv):
            rx = str(val["regex"])
            if t == "employee" and rx.replace("|", "").isalnum():
                # a list of allowed people: say who they are
                codes = [c for c in rx.upper().split("|") if c]
                errs.append(f"{f.get('label') or key} must be one of: "
                            + ", ".join(f"{_emp_name_safe(c)} ({c})" for c in codes) + ".")
            else:
                errs.append(f"{f.get('label') or key} is not in the expected format.")
    return errs


# ══════════════════════════════════════════════════════════════════════════
#  ASSIGNEES
# ══════════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════════
#  PROJECT-WISE DOERS  —  doer_rule 'project' (21_project_wise_doer_rule.sql)
#
#  No step-level primary / secondary. The Designer offers it as three doer
#  choices, told apart by the step's doer_ref:
#    Proposer / Doer map   doer_ref = that map (New Task Creation: proposer at
#                          P2, doer at P5); the project rows name the people
#                          of projects the map does not cover (Duets,
#                          Sundarvan, ...) - a project's own row wins
#    Project-wise doer     no doer_ref: only the project rows
#    QS Maker / Checker    doer_ref = a QS Maker / Checker map (BOQ group)
#  A row may also read a map itself (doer_source != 'person', doer_ref).
#  A task whose project has no row and no map answer gets NO doer:
#  _enter_step refuses it (FmsError) rather than hand it to somebody nobody
#  chose. Under every other rule doer_source is ignored ('person').
# ══════════════════════════════════════════════════════════════════════════

PD_SOURCE_PERSON = "person"
# 'raiser': the row's primary is whoever raised the task (its secondaries
# stay) - WO Requisition All Project P6 for projects with no P6 doer of their
# own; usable under every doer rule.
PD_SOURCE_RAISER = "raiser"
PD_MAP_SOURCES = ("proposer_doer_map", "qs_maker_checker")
PD_SOURCES = (PD_SOURCE_PERSON, PD_SOURCE_RAISER) + PD_MAP_SOURCES


def fms_pd_is_map(pd):
    """Is this project-wise row read from a doer map (not a named person)?"""
    return bool(pd) and str(pd.get("doer_source") or PD_SOURCE_PERSON).lower() in PD_MAP_SOURCES


def fms_pd_is_raiser(pd):
    """Is this project-wise row's primary the task's raiser?"""
    return bool(pd) and str(pd.get("doer_source") or "").lower() == PD_SOURCE_RAISER


def fms_step_map_refs(st):
    """The doer maps a step reads its doer from: its own doer_ref under 'map',
    the map rows' doer_ref under 'project'."""
    rule = (st.get("doer_rule") or "").lower()
    if rule == "map":
        return {str(st.get("doer_ref") or "").strip()} - {""}
    if rule == "project":
        return ({str(st.get("doer_ref") or "").strip()}
                | {str(pd.get("doer_ref") or "").strip()
                   for pd in (st.get("project_doers") or {}).values() if fms_pd_is_map(pd)}) - {""}
    return set()


def fms_assignees(step, task, values, lookups=None):
    """(actual_doer_code, pool_csv) for a task entering `step`.

    doer_rule: fixed | raiser | raiser_hod | step_doer | field | pool | round_robin
    | map (doer_ref = a tracker_config.doer_maps name; see fms_map_lookup)
    | project (per project row: a person or a map; see PROJECT-WISE DOERS).
    When step["project_doers"] has a row for the task's project, that row's
    primary / secondary replace the step's own before the rule is applied.
    `task` uses engine names (created_by, task_id, ...); `values` the form
    answers known so far.  `lookups` supplies the DB-backed bits (callables):
        hod(code) -> code, step_doer(step_code) -> code,
        field(field_key) -> value, rr_last(step_code) -> code,
        map(map_name, task, values) -> code
    Any rule that cannot resolve falls back to primary_emp_code.  The pool is
    the doer plus secondary_emp_codes (round_robin: the doer only)."""
    lk = lookups or {}
    task, values = task or {}, values or {}
    primary = str(step.get("primary_emp_code") or "").strip().upper()
    secondary = _codes(step.get("secondary_emp_codes"))
    # Project-wise doers (fms_step_project_doer) override the step's own
    # primary / secondary for a task of that project, under every rule.
    proj = str(task.get("project") or values.get("project") or "").strip().upper()
    pd = (step.get("project_doers") or {}).get(proj) if proj else None
    if proj and not pd and step.get("project_doers"):
        # Old rows keep legacy spellings ('Duet', 'Sangam'): read them through
        # the fms_project aliases. Best effort - no DB, no alias lookup.
        try:
            canon = fms_canonical_project(proj, fms_project_rows(), allow_alias=True)
        except Exception:
            canon = None
        if canon:
            pd = step["project_doers"].get(canon.strip().upper())
    if pd:
        primary = str(pd.get("primary_emp_code") or "").strip().upper()
        secondary = _codes(pd.get("secondary_emp_codes"))
        if fms_pd_is_raiser(pd):
            primary = (_codes(task.get("created_by")) or [""])[0]
    rule = (step.get("doer_rule") or "fixed").lower()
    ref = str(step.get("doer_ref") or "").strip()
    if rule == "project":
        # Never the step's own primary. A project's own row decides; a
        # project without one reads the step's map (doer_ref: the Proposer /
        # Doer or QS Maker / Checker map) - or, with no map, nobody.
        if fms_pd_is_map(pd):
            rule, ref = "map", str(pd.get("doer_ref") or "").strip()
            primary, secondary = "", []
        elif pd:
            rule = "fixed"
        else:
            primary, secondary = "", []
            rule = "map" if ref else "fixed"

    def call(name, *a):
        fn = lk.get(name)
        try:
            return fn(*a) if fn else None
        except Exception:
            log.exception("fms_assignees lookup %s failed", name)
            return None

    doer = None
    if rule == "raiser":
        doer = task.get("created_by")
    elif rule == "raiser_hod":
        raiser = str(task.get("created_by") or "").strip()
        doer = call("hod", raiser) if raiser else None
    elif rule == "step_doer":
        doer = call("step_doer", ref) if ref else None
    elif rule == "field":
        doer = values.get(ref) if ref else None
        if not doer and ref:
            doer = call("field", ref)
    elif rule == "map":
        # A mapping table the users edit (tracker_config.doer_maps[doer_ref]),
        # keyed by task fields: the doer is read from it live. "@step" = the
        # code of the step being entered (a table keyed by step, e.g. HR
        # Joining's step_doer_map). A map with a "backup" column answers
        # {"doer", "backup", "matched"}: a matched row's backup replaces the
        # step's secondary_emp_codes (opt-in).
        got = call("map", ref, task, {**values, "@step": step.get("step_code") or ""}) if ref else None
        if isinstance(got, dict):
            doer = got.get("doer")
            if got.get("matched"):
                b = got.get("backup")
                secondary = _codes(",".join(b) if isinstance(b, (list, tuple, set)) else b)
        else:
            doer = got
    elif rule == "pool":
        doer = primary or (secondary[0] if secondary else None)
    elif rule == "round_robin":
        members = _codes(",".join([primary] + secondary))
        if members:
            last = str(call("rr_last", step.get("step_code")) or "").strip().upper()
            i = members.index(last) + 1 if last in members else 0
            doer = members[i % len(members)]
            return doer, doer
    doer = (_codes(doer) or [None])[0] or primary or (secondary[0] if secondary else "")
    pool = _csv([doer] + secondary)
    return doer, pool


def _db_lookups(cur, defn, task_id, parent_id=None):
    db = defn["task_db"]

    def hod(code):
        cur.execute("SELECT alcovedb_2024.emp_hod(%s) AS h", (code,))
        return ((_codes((cur.fetchone() or {}).get("h")) or [None])[0])

    def step_doer(step_code):
        cols = _cols_for(defn, "task_updates", "submit_by") + \
            _cols_for(defn, "task_updates", "actual_doer")
        if not cols:
            return None
        order = _col(defn, "task_updates", "update_id") or _col(defn, "task_updates", "actual_time")
        sel = ", ".join(f"`{c}`" for c in cols)
        tu_id, tu_from = _tu_key(defn)
        for tid in [t for t in (task_id, parent_id) if t]:
            cur.execute(f"""SELECT {sel} FROM {_qt(defn, 'task_updates')}
                             WHERE `{tu_id}` = %s AND `{tu_from}` = %s
                             {f'ORDER BY `{order}` DESC' if order else ''} LIMIT 1""",
                        (tid, step_code))
            r = cur.fetchone()
            if r:
                for c in cols:
                    if r.get(c) and str(r[c]).upper() not in ("SYSTEM", "PUBLIC"):
                        return r[c]
        return None

    def field(key):
        for tid in [t for t in (task_id, parent_id) if t]:
            cur.execute("""SELECT value FROM alcovedb_2024.fms_task_value
                            WHERE task_db = %s AND task_id = %s AND field_key = %s AND is_view = 1
                            ORDER BY id DESC LIMIT 1""", (db, tid, key))
            r = cur.fetchone()
            if r and r.get("value"):
                return r["value"]
        # No stored answer: the tasks column a form field of that key fills
        # (rows written before the engine, e.g. FMS Purchase's
        # allocate_emp_code). Only for a field with a task_column.
        col = fms_field_task_column(defn, key)
        if col and task_id:
            tcol = _col(defn, "tasks", "task_id") or "task_id"
            cur.execute(f"SELECT `{col}` AS v FROM {_qt(defn, 'tasks')} WHERE `{tcol}` = %s",
                        (task_id,))
            r = cur.fetchone()
            if r and r.get("v") not in (None, ""):
                return r["v"]
        return None

    def rr_last(step_code):
        cur.execute("""SELECT value FROM alcovedb_2024.fms_task_value
                        WHERE task_db = %s AND step_code = %s AND field_key = '__rr' AND is_view = 1
                        ORDER BY id DESC LIMIT 1""", (db, step_code))
        r = cur.fetchone()
        return r["value"] if r else None

    def map_(name, task, values):
        return fms_map_doer(defn, name, task, values)

    return {"hod": hod, "step_doer": step_doer, "field": field, "rr_last": rr_last,
            "map": map_}


# ══════════════════════════════════════════════════════════════════════════
#  DOER MAPS  —  doer_rule 'map' (opt-in, tracker_config.doer_maps)
#
#  A doer that depends on several task fields and lives in a table the users
#  edit (New Task Creation: Proposer / Doer per project + budget head +
#  department, new_task_creation_fms.proposer_doer_map) is read from that
#  table, live, instead of being copied into project-wise doers:
#
#    tracker_config.doer_maps = {
#      "<name>": {
#        "table": "<db>.<table>",            the mapping table (read only here)
#        "key":   "id",                      its row key (the editor page)
#        "code":  "<column>",                the employee code returned
#        "match": {"<column>": "<value>"},   every column must equal the task's
#                                            value; "project" = the task's
#                                            project, any other name = a form
#                                            answer / tasks column of that key
#        "project_keys": {"<fms_project>": "<table value>"},
#                                            optional: how a project is spelt in
#                                            the table; an unlisted project
#                                            matches no row
#        "optional": ["<column>"]            optional: when no row matches
#                                            exactly, retry ignoring the task's
#                                            value for these columns, among rows
#                                            that leave them empty
#        "backup": "<column>"                optional: a matched row's backup
#                                            code(s) become the step's pool
#                                            besides the doer (replacing its
#                                            secondary_emp_codes); edited on the
#                                            same page ("backup_label")
#        "fallback": ["<column>", ...]       optional: more code columns of the
#                                            same row, tried in order when
#                                            "code" gives nobody (HR Exit: the
#                                            leaver's HOD_ID, else
#                                            Reporting_DOER_id)
#        "exclude": "<value key>"            optional: a code equal to that task
#                                            value is passed over (HR Exit: the
#                                            leaver is never his own doer)
#        "active_only": true                 optional: an INACTIVE employee's
#                                            code is passed over (the next
#                                            fallback column is tried)
#      }}
#  A "match" value "@step" is the code of the step being entered (a table
#  keyed by step, HR Joining's step_doer_map: {"step": "@step"}).
#
#  fms_step.doer_rule = 'map', doer_ref = "<name>".  No row, or a row with an
#  empty code: the rule finds nobody and the step's primary (or its
#  project-wise doer) is used, as for every other rule.  With "fallback",
#  "exclude" or "active_only" a code without a letter or digit ('-') counts
#  as empty.
#  A map without "key" is read only (no /fms/<key>/doer-map editor): e.g. a
#  map over alcovedb_2024.employee_master.
# ══════════════════════════════════════════════════════════════════════════

MAP_TTL = 30
_MAP_ROWS = {}            # (table, columns) -> (at, rows)
_MAP_LOCK = threading.Lock()


def fms_doer_map_spec(defn, name):
    """The doer map `name` of this FMS (validated), or None."""
    maps = (defn.get("tracker_config") or {}).get("doer_maps") or {}
    spec = maps.get(str(name or "").strip()) if isinstance(maps, dict) else None
    if not isinstance(spec, dict) or fms_doer_map_errors(spec):
        return None
    return spec


def fms_doer_map_errors(spec):
    """Pure: what is wrong with one doer map spec ([] when fine)."""
    errs = []
    if not isinstance(spec, dict):
        return ["a doer map must be a JSON object"]
    parts = str(spec.get("table") or "").split(".")
    if len(parts) != 2 or not all(_IDENT.match(p) for p in parts):
        errs.append("“table” must be <db>.<table>")
    if not _IDENT.match(str(spec.get("code") or "")):
        errs.append("“code” must be a column name")
    match = spec.get("match")
    if not isinstance(match, dict) or not match:
        errs.append("“match” must map at least one column to a value")
    else:
        for col, key in match.items():
            if not _IDENT.match(str(col)) or not str(key or "").strip():
                errs.append(f"“match” {col}: needs a column name and a value key")
    for col in spec.get("optional") or []:
        if not isinstance(match, dict) or col not in match:
            errs.append(f"“optional” {col} is not a matched column")
    if spec.get("key") and not _IDENT.match(str(spec["key"])):
        errs.append("“key” must be a column name")
    if spec.get("backup") and not _IDENT.match(str(spec["backup"])):
        errs.append("“backup” must be a column name")
    pk = spec.get("project_keys")
    if pk is not None and not isinstance(pk, dict):
        errs.append("“project_keys” must map project names to table values")
    fb = spec.get("fallback")
    if fb is not None and not (
            (isinstance(fb, str) and fb.strip())
            or (isinstance(fb, list) and all(_IDENT.match(str(c)) for c in fb))):
        errs.append("“fallback” must name another doer map / \"@field:<field key>\", "
                    "or be a list of column names of the same row")
    ex = spec.get("exclude")
    if ex is not None and not str(ex).strip():
        errs.append("“exclude” must name a task value (e.g. employee_code)")
    return errs


def _map_fallback_columns(spec):
    """A LIST "fallback" = other code columns of the same row (HR Exit:
    HOD, then Reporting DOER).  A TEXT "fallback" is another map /
    "@field:<key>" instead (BOQ maker / checker), handled by fms_map_doer."""
    fb = spec.get("fallback")
    return fb if isinstance(fb, list) else []


def _map_code_columns(spec):
    """The code column plus the map's "fallback" columns, in order."""
    out = [spec["code"]]
    for c in _map_fallback_columns(spec):
        if _IDENT.match(str(c)) and c not in out:
            out.append(c)
    return out


def _map_norm(v):
    return "" if v is None else str(v).strip().lower()


def fms_map_project_key(spec, project):
    """The table's spelling of `project` (project_keys), the project itself
    when the map has no project_keys, None when it is not listed there."""
    p = str(project or "").strip()
    pk = spec.get("project_keys")
    if not pk:
        return p
    return next((v for k, v in pk.items() if str(k).strip().upper() == p.upper()), None)


def fms_map_find(spec, rows, values, project=None):
    """Pure: the first mapping row for these task values, or None.

    values = form answers / tasks columns by field key; project = the task's
    (canonical) project.  An exact match on every "match" column wins; failing
    that, the "optional" columns are ignored among rows that leave them empty
    (a department posted for a budget head that has no departments)."""
    values = values or {}
    want = {}
    for col, key in (spec.get("match") or {}).items():
        if str(key).strip() == "project":
            p = fms_map_project_key(spec, project if project not in (None, "")
                                    else _ctx_value(values, "project"))
            if p is None:
                return None
            want[col] = _map_norm(p)
        else:
            want[col] = _map_norm(_ctx_value(values, str(key).strip()))

    def scan(ignore):
        for r in rows or []:
            ok = True
            for col, w in want.items():
                rv = _map_norm(r.get(col))
                if (rv != "") if col in ignore else (rv != w):
                    ok = False
                    break
            if ok:
                return r
        return None

    hit = scan(set())
    opt = {c for c in (spec.get("optional") or []) if c in want and want[c] != ""}
    if hit is None and opt:
        hit = scan(opt)
    return hit


def fms_map_lookup(spec, rows, values, project=None, active=None):
    """Pure: the employee code the map gives for these task values, or None
    (no row, or the row's code is empty: 'NA' / to be decided).  `active` =
    the codes of employees not INACTIVE, used by a map with "active_only"
    (None = not known: nobody is passed over for it)."""
    r = fms_map_find(spec, rows, values, project)
    if not r:
        return None
    if not _map_fallback_columns(spec) and spec.get("exclude") in (None, "") \
            and not spec.get("active_only"):
        return (_codes(r.get(spec["code"])) or [None])[0]
    # Opt-in: first real code over code + fallback columns, never the
    # excluded task value (the leaver himself).
    skip = ""
    if spec.get("exclude") not in (None, ""):
        skip = str(_ctx_value(values or {}, str(spec["exclude"]).strip()) or "").strip().upper()
    live = {str(c).strip().upper() for c in active} \
        if (spec.get("active_only") and active is not None) else None
    for col in _map_code_columns(spec):
        for c in _codes(r.get(col)):
            if re.search(r"[A-Z0-9]", c) and c != skip and (live is None or c in live):
                return c
    return None


def fms_map_codes(spec, rows):
    """Pure: every code the map's code (and fallback) columns hold (who may
    raise by it / sees the FMS in the sidebar)."""
    out = set()
    for r in rows or []:
        for col in _map_code_columns(spec):
            out |= set(_codes(r.get(col)))
    return out


def fms_map_rows(spec, force=False):
    """The mapping table's rows (key, code and match columns), cached MAP_TTL s.
    [] when the table cannot be read (logged)."""
    db, table = str(spec["table"]).split(".")
    cols = []
    for c in [spec.get("key")] + _map_code_columns(spec) + [spec.get("backup")] \
            + list((spec.get("match") or {}).keys()) + list(spec.get("columns") or []):
        if c and _IDENT.match(str(c)) and c not in cols:
            cols.append(c)
    ck = (db.lower(), table.lower(), tuple(cols))
    with _MAP_LOCK:
        hit = _MAP_ROWS.get(ck)
        if hit and not force and _time.time() - hit[0] < MAP_TTL:
            return hit[1]
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {', '.join(f'`{c}`' for c in cols)} FROM {_q(db, table)}")
                rows = list(cur.fetchall())
        finally:
            conn.close()
    except Exception:
        log.exception("doer map %s.%s unreadable", db, table)
        return hit[1] if hit else []
    with _MAP_LOCK:
        _MAP_ROWS[ck] = (_time.time(), rows)
    return rows


def fms_map_bust():
    with _MAP_LOCK:
        _MAP_ROWS.clear()


def _map_values(defn, task, values):
    """Task values a map matches on: tasks columns of form fields with a
    task_column (old rows), overlaid by the form answers."""
    return _route_values(defn, (task or {}).get("raw"), values)


def _map_project(task, values):
    p = str((task or {}).get("project") or (values or {}).get("project") or "").strip()
    if not p:
        return p
    try:
        return fms_canonical_project(p, fms_project_rows(), allow_alias=True) or p
    except Exception:
        return p


def fms_map_backup_codes(spec, rows):
    """Pure: every code the map's "backup" column holds (sidebar access)."""
    col = spec.get("backup")
    out = set()
    for r in (rows or []) if col else []:
        out |= set(_codes(r.get(col)))
    return out


def fms_map_answer(spec, rows, values, project=None, active=None):
    """Pure: what doer_rule 'map' gets from one map.  The doer code (or None)
    for a map without "backup"; with it {"doer", "backup": [codes],
    "matched": bool} (fms_assignees uses a matched row's backup as the pool).
    `active`: see fms_map_lookup ("active_only" maps)."""
    if not spec.get("backup"):
        return fms_map_lookup(spec, rows, values, project, active)
    r = fms_map_find(spec, rows, values, project)
    if not r:
        return {"doer": None, "backup": [], "matched": False}
    return {"doer": (_codes(r.get(spec["code"])) or [None])[0],
            "backup": _codes(r.get(spec["backup"])), "matched": True}


def fms_map_doer(defn, name, task, values, _seen=None, field_fallback=True):
    """doer_rule 'map': what the map `name` gives for this task, or None.

    A map with a "backup" column (HR Joining) returns fms_map_answer's
    {"doer", "backup", "matched"}.  Otherwise the doer code; then the opt-in
    spec key "fallback" (BOQ maker / checker): when the map finds nobody (no
    row, or the row's code is empty), ask that other doer map ("department"
    table -> budget-head table), or "@field:<key>" = the task's answer /
    tasks column of that form field (the person the raiser picked where the
    list names nobody).  Chains are followed once each."""
    seen = set() if _seen is None else _seen
    if name in seen:
        return None
    seen.add(name)
    spec = fms_doer_map_spec(defn, name)
    if not spec:
        log.warning("%s: doer map %r is not defined (tracker_config.doer_maps)",
                    defn.get("fms_key"), name)
        return None
    active = None
    if spec.get("active_only"):
        try:
            active = {str(e.get("emp_code") or "").strip().upper() for e in active_employees()}
        except Exception:
            log.exception("active employees unreadable (doer map %s)", name)
        active = active or None          # an empty / failed list passes nobody over
    vals = _map_values(defn, task, values)
    if spec.get("backup"):
        return fms_map_answer(spec, fms_map_rows(spec), vals, _map_project(task, values), active)
    code = fms_map_lookup(spec, fms_map_rows(spec), vals, _map_project(task, values), active)
    if code:
        return code
    fb = spec.get("fallback")
    fb = fb.strip() if isinstance(fb, str) else ""
    if not fb:
        return None
    if fb.lower().startswith("@field:"):
        if not field_fallback:
            return None
        v = _ctx_value(vals, fb.split(":", 1)[1].strip())
        return (_codes(v) or [None])[0] if v not in (None, "") else None
    return fms_map_doer(defn, fb, task, values, seen, field_fallback)


def fms_options_from_map(defn, field, emp=None):
    """A select field whose options are {"map": name, "column": col
    [, "mine": true, "all_for": [codes]]}: the distinct non-empty values of
    that column in the map's table, sorted; with "mine", only the rows whose
    code is `emp` (everyone listed in all_for sees every value).  A field
    with list options is returned as it is (its own list)."""
    o = field.get("options")
    if not isinstance(o, dict) or not o.get("map"):
        return o if isinstance(o, list) else []
    spec = fms_doer_map_spec(defn, o["map"])
    col = str(o.get("column") or "")
    if not spec or not _IDENT.match(col):
        return []
    spec = {**spec, "columns": [col]}
    rows = fms_map_rows(spec)
    e = str(emp or "").strip().upper()
    if o.get("mine") and e and e not in {str(x).strip().upper() for x in o.get("all_for") or []}:
        rows = [r for r in rows if e in _codes(r.get(spec["code"]))]
    return sorted({str(r.get(col)).strip() for r in rows
                   if r.get(col) is not None and str(r.get(col)).strip()}, key=str.lower)


def _resolve_field_options(defn, fields, emp=None):
    """Copies of `fields` with map-driven options turned into lists."""
    out = []
    for f in fields or []:
        if isinstance(f.get("options"), dict) and f["options"].get("map"):
            f = {**f, "options": fms_options_from_map(defn, f, emp)}
        out.append(f)
    return out


# ══════════════════════════════════════════════════════════════════════════
#  PROJECTS  —  the fixed list in alcovedb_2024.fms_project; nothing else is
#  ever written into a task's project column.
# ══════════════════════════════════════════════════════════════════════════

_PROJ = {"at": 0.0, "rows": None}


def fms_project_rows(force=False):
    """[{project_name, aliases: [...]}] (is_view=1, ORDER BY sort), 10 min cache."""
    if not force and _PROJ["rows"] is not None and _time.time() - _PROJ["at"] < 600:
        return _PROJ["rows"]
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT project_name, aliases FROM alcovedb_2024.fms_project
                            WHERE is_view = 1 ORDER BY sort, project_name""")
            rows = [{"project_name": r["project_name"],
                     "aliases": _jload(r.get("aliases"), []) or []} for r in cur.fetchall()]
    finally:
        conn.close()
    _PROJ.update(rows=rows, at=_time.time())
    return rows


def fms_projects(force=False):
    """The project names, in display order."""
    return [r["project_name"] for r in fms_project_rows(force)]


def fms_canonical_project(value, project_rows, allow_alias=False):
    """The fms_project spelling of `value`, or None when it is not on the
    list.  Matching ignores case and extra blanks only.  Aliases (old
    spellings) are accepted only with allow_alias — for machine feeds
    (link / api / schedule) carrying legacy task data, never for a form."""
    v = re.sub(r"\s+", " ", str(value or "")).strip().upper()
    if not v:
        return None
    for r in project_rows or []:
        name = r["project_name"] if isinstance(r, dict) else str(r)
        if name.strip().upper() == v:
            return name
    if allow_alias:
        for r in project_rows or []:
            if isinstance(r, dict) and any(re.sub(r"\s+", " ", str(a)).strip().upper() == v
                                           for a in r.get("aliases") or []):
                return r["project_name"]
    return None


def fms_project_values(tracker_config):
    """tracker_config.project_values -> [str]: the extra values one FMS may
    keep in tasks.project (the Budget Actual stream letters 'A'..'H' and
    'ALL', as every row of those schemas carries them; their
    UNIQUE (task_name, project) index needs a distinct value per stream)."""
    tc = tracker_config if isinstance(tracker_config, dict) else (_jload(tracker_config, {}) or {})
    vals = tc.get("project_values")
    if not isinstance(vals, (list, tuple)):
        return []
    out = []
    for v in vals:
        s = re.sub(r"\s+", " ", str(v if v is not None else "")).strip()
        if s and s.upper() not in {o.upper() for o in out}:
            out.append(s[:150])
    return out


def fms_split_child_project(defn, parent_project, branch):
    """Pure: tasks.project of a split child.  The parent's project, unless
    the definition opts in (tracker_config.split_project_from_branch) and
    the branch arrow's label is one of its project_values: then that value
    (its spelling in project_values)."""
    b = re.sub(r"\s+", " ", str(branch or "")).strip().upper()
    if b and (defn or {}).get("split_project_from_branch"):
        for pv in (defn or {}).get("project_values") or ():
            if str(pv).strip().upper() == b:
                return pv
    return parent_project


def fms_task_project(value, project_rows, project_values=(), allow_alias=False):
    """The value written to tasks.project: one of the FMS's own
    project_values (its spelling), else the fms_project name
    (fms_canonical_project); None when neither."""
    v = re.sub(r"\s+", " ", str(value or "")).strip().upper()
    if not v:
        return None
    for pv in project_values or ():
        if str(pv).strip().upper() == v:
            return pv
    return fms_canonical_project(value, project_rows, allow_alias=allow_alias)


# ══════════════════════════════════════════════════════════════════════════
#  ACCESS
# ══════════════════════════════════════════════════════════════════════════

# Roles (docs/FMS_ENGINE_DESIGN.md):
#   designer (fms_access)        design and publish flows
#   admin    (fms_access)        see ALL tasks of every FMS, with Cancel
#   viewer   (fms_definition_access, per FMS)  see all tasks of that FMS, read-only
#   raiser   (fms_definition_access, per FMS)  may raise; or fms_definition.raise_open
# Submitting a step is only ever the step's doer / pool.
_ACCESS = {"at": 0.0, "designer": set(), "admin": set(), "fms": {}}


def _load_access(force=False):
    if not force and _time.time() - _ACCESS["at"] < 60:
        return _ACCESS
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute("""SELECT emp_code, role FROM alcovedb_2024.fms_access WHERE is_view = 1""")
                roles = {"designer": set(), "admin": set()}
                for r in cur.fetchall():
                    roles.setdefault(r["role"], set()).add(str(r["emp_code"]).strip().upper())
                per_fms = {}
                try:
                    cur.execute("""SELECT fms_id, emp_code, role FROM alcovedb_2024.fms_definition_access
                                    WHERE is_view = 1""")
                    for r in cur.fetchall():
                        per_fms.setdefault(int(r["fms_id"]), {}).setdefault(r["role"], set()).add(
                            str(r["emp_code"]).strip().upper())
                except Exception:
                    log.exception("fms_definition_access unreadable")
                _ACCESS.update(designer=roles["designer"], admin=roles["admin"], fms=per_fms,
                               at=_time.time())
        finally:
            conn.close()
    except Exception:
        log.exception("fms_access unreadable")
    return _ACCESS


def fms_designers(force=False):
    return _load_access(force)["designer"]


def fms_is_designer(emp_code):
    return str(emp_code or "").strip().upper() in _load_access()["designer"]


def fms_is_admin(emp_code):
    return str(emp_code or "").strip().upper() in _load_access()["admin"]


def _fms_role(defn, emp_code, role):
    e = str(emp_code or "").strip().upper()
    return e in _load_access()["fms"].get(int(defn.get("fms_id") or 0), {}).get(role, set())


def fms_can_view_all(defn, emp_code):
    """All tasks of this FMS: admins, designers, and this FMS's viewers and
    super users (super users may also act on any step - fms_submitters)."""
    return (fms_is_admin(emp_code) or fms_is_designer(emp_code)
            or _fms_role(defn, emp_code, "viewer") or _fms_role(defn, emp_code, "superuser"))


def fms_can_cancel(emp_code):
    return fms_is_admin(emp_code)


_HODS = {"at": 0.0, "codes": set()}


def fms_active_hods():
    """Live set of ACTIVE employees who are someone's HOD (employee_master)."""
    if _time.time() - _HODS["at"] < 300:
        return _HODS["codes"]
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute("""SELECT DISTINCT UPPER(TRIM(h.Emp_Code)) AS c
                                 FROM alcovedb_2024.employee_master e
                                 JOIN alcovedb_2024.employee_master h
                                   ON h.Emp_Code = TRIM(e.HOD_ID) COLLATE utf8mb4_general_ci
                                WHERE e.STATUS = 'ACTIVE' AND h.STATUS = 'ACTIVE'""")
                _HODS["codes"] = {r["c"] for r in cur.fetchall() if r["c"]}
                _HODS["at"] = _time.time()
        finally:
            conn.close()
    except Exception:
        log.exception("active HOD list unreadable")
    return _HODS["codes"]


def fms_p1_doers(defn):
    """Codes set as doers of the FMS's P1 step (the step coded 'P1', else the
    first step after START): primary, secondary and project-wise. Empty when
    P1 is done by the raiser / a form field rather than named people."""
    steps = defn.get("steps") or {}
    st = steps.get("P1")
    if st is None:
        st = next((steps[c] for c in defn.get("order") or []
                   if steps[c].get("type") not in ("start", "stop")), None)
    if not st or (st.get("doer_rule") or "fixed").lower() not in ("fixed", "pool", "round_robin"):
        return set()
    codes = set(_codes(st.get("primary_emp_code"))) | set(_codes(st.get("secondary_emp_codes")))
    for pd in (st.get("project_doers") or {}).values():
        codes |= set(_codes(pd.get("primary_emp_code"))) | set(_codes(pd.get("secondary_emp_codes")))
    return {c for c in codes if c not in ("HOD", "SYSTEM")}


def fms_can_raise(defn, emp_code):
    """The FMS's raisers (fms_definition_access role 'raiser'; the emp_code
    'HOD' there means every active HOD, read live), the doers of its P1 step,
    anyone when raise_open, All Access Admins (role 'admin', every FMS), and
    designers on a draft only (testing)."""
    e = str(emp_code or "").strip().upper()
    if defn.get("raise_open") or _fms_role(defn, e, "raiser"):
        return True
    # All Access Admins (the 'admin' role) raise on every FMS (owner, 04-Dec-2026)
    if e and e in _load_access()["admin"]:
        return True
    # Named as a P1 doer = may raise, admins included (being named overrides
    # the admins' view/cancel-only default).
    if e and e in fms_p1_doers(defn):
        return True
    acc = _load_access()
    if (_fms_role(defn, "HOD", "raiser") and e in fms_active_hods()
            and e not in (acc["admin"] | acc["designer"])):
        return True
    if e and fms_raise_rules(defn) and _may_raise_by_rules(defn, e, acc):
        return True
    return defn.get("status") == "draft" and fms_is_designer(e)


# ── tracker_config.raise_when (opt-in) ──────────────────────────────────
#  A list of conditions (the arrow-condition language, plus "raiser_map":
#  "<doer map>" = the raiser is the code that map gives for the raised
#  values). A human raise is accepted only when at least one matches, e.g.
#    [{"raiser_in": ["AR000623"]},
#     {"project_in": ["THE CURVE"], "raiser_map": "proposer"},
#     {"raiser_in": ["HOD"], "field": {"key": "project", "not_in": ["THE CURVE"]}},
#     {"raiser_in": ["HOD"], "map_empty": "proposer"}]   (the map names nobody)
#  The Raise button shows for whoever could match some rule (named in its
#  raiser_in, an active HOD where it says HOD, a code of its raiser_map, or
#  anyone when the rule does not restrict the raiser).  Without raise_when
#  nothing changes.

def fms_raise_rules(defn):
    rules = (defn.get("tracker_config") or {}).get("raise_when")
    return [r for r in rules if isinstance(r, dict)] if isinstance(rules, list) else []


def _cond_map_names(cond):
    names = set()
    if isinstance(cond, dict):
        for key in ("raiser_map", "map_empty"):
            if str(cond.get(key) or "").strip():
                names.add(str(cond[key]).strip())
        for c in _cond_list(cond.get("any")):
            names |= _cond_map_names(c)
    return names


def fms_raise_allowed(rules, ctx):
    """Pure: does any raise_when rule hold for this raise (ctx =
    fms_route_context with the maps resolved)?"""
    return any(fms_condition_matches(r, ctx) for r in rules or [])


def fms_rule_may_raise(rule, emp, hods=(), map_codes=None, oversight=()):
    """Pure: could `emp` raise under `rule` for SOME values (the button)?
    An active HOD counts where the rule says HOD unless he is an admin /
    designer (`oversight`), as for the role 'HOD'."""
    if not isinstance(rule, dict):
        return False
    e = str(emp or "").strip().upper()
    if "raiser_in" in rule:
        codes = {str(x).strip().upper() for x in _cond_list(rule["raiser_in"])}
        if not (e in codes or ("HOD" in codes and e in set(hods or ()) and e not in set(oversight or ()))):
            return False
    if str(rule.get("raiser_map") or "").strip():
        if e not in (map_codes or {}).get(str(rule["raiser_map"]).strip(), set()):
            return False
    if "any" in rule:
        subs = [c for c in _cond_list(rule["any"]) if isinstance(c, dict)]
        if not any(fms_rule_may_raise(c, e, hods, map_codes, oversight) for c in subs):
            return False
    return bool(e)


def _may_raise_by_rules(defn, e, acc):
    rules = fms_raise_rules(defn)
    hods = fms_active_hods() if any(_cond_mentions_hod(r) for r in rules) else set()
    map_codes = {}
    for n in set().union(*[_cond_map_names(r) for r in rules]):
        spec = fms_doer_map_spec(defn, n)
        if spec:
            map_codes[n] = fms_map_codes(spec, fms_map_rows(spec))
    return any(fms_rule_may_raise(r, e, hods, map_codes, acc["admin"] | acc["designer"])
               for r in rules)


def _check_raise_rules(defn, raiser, project, values):
    """fms_raise: refuse a human raise no raise_when rule allows (All Access
    Admins - role 'admin' - raise on every FMS, owner 04-Dec-2026)."""
    rules = fms_raise_rules(defn)
    if not rules or str(raiser or "").strip().upper() in _load_access()["admin"]:
        return
    maps = {}
    for n in set().union(*[_cond_map_names(r) for r in rules]):
        spec = fms_doer_map_spec(defn, n)
        if spec:
            maps[n] = fms_map_lookup(spec, fms_map_rows(spec), values, project)
    hods = fms_active_hods() if any(_cond_mentions_hod(r) for r in rules) else None
    ctx = fms_route_context(raiser=raiser, from_stage="", project=project, values=values,
                            hods=hods, maps=maps)
    if not fms_raise_allowed(rules, ctx):
        raise FmsError(str((defn.get("tracker_config") or {}).get("raise_when_message")
                           or "You may not raise a task with these values."))


# ── tracker_config.raise_when_narrow (opt-in) ───────────────────────────
#  ["<project field>", "<select field>"]: the raise form lists only what
#  raise_when lets the signed-in user raise - the projects with at least one
#  allowed value of the select, and for the chosen project only its allowed
#  values (owner 16-Dec-2026, FMS - BUDGET - NEW / MODIFICATION & RELEASE:
#  each raiser sees only their own projects and budget types).  fms_raise
#  still applies raise_when on submit; All Access Admins see everything.

def fms_raise_when_choices(defn, emp, fields, projects=()):
    """{"project": key, "field": key, "allowed": {project: [values]}} for
    `emp`, or None (not configured / no rules / admin / fields missing)."""
    cfg = (defn.get("tracker_config") or {}).get("raise_when_narrow")
    if not (isinstance(cfg, list) and len(cfg) == 2):
        return None
    rules = fms_raise_rules(defn)
    e = str(emp or "").strip().upper()
    if not rules or not e or e in _load_access()["admin"]:
        return None
    pkey, tkey = (str(x).strip() for x in cfg)
    pf = next((f for f in fields or [] if f.get("field_key") == pkey), None)
    tf = next((f for f in fields or [] if f.get("field_key") == tkey), None)
    if not pf or not tf or not isinstance(tf.get("options"), list):
        return None
    plist = pf.get("options") if isinstance(pf.get("options"), list) and pf.get("options") \
        else list(projects or [])
    hods = fms_active_hods() if any(_cond_mentions_hod(r) for r in rules) else None
    specs = {}
    for n in set().union(*[_cond_map_names(r) for r in rules]):
        spec = fms_doer_map_spec(defn, n)
        if spec:
            specs[n] = (spec, fms_map_rows(spec))
    allowed = {}
    for p in plist:
        ok = []
        for t in tf["options"]:
            values = {pkey: p, tkey: t}
            maps = {n: fms_map_lookup(s, rows, values, p) for n, (s, rows) in specs.items()}
            ctx = fms_route_context(raiser=e, from_stage="", project=p, values=values,
                                    hods=hods, maps=maps)
            if fms_raise_allowed(rules, ctx):
                ok.append(t)
        if ok:
            allowed[p] = ok
    return {"project": pkey, "field": tkey, "allowed": allowed}


def fms_apply_raise_when_choices(fields, choices):
    """Pure: copies of the raise fields with the project field's options cut
    to `choices`' projects and the select's to every value allowed anywhere
    (raise.html narrows the select further per chosen project)."""
    if not choices:
        return fields
    allowed = choices["allowed"]
    anyv = {v for vs in allowed.values() for v in vs}
    out = []
    for f in fields:
        if f.get("field_key") == choices["project"]:
            f = dict(f, options=list(allowed))
        elif f.get("field_key") == choices["field"]:
            f = dict(f, options=[v for v in f.get("options") or [] if v in anyv])
        out.append(f)
    return out


# ── tracker_config.raise_doer_required (opt-in) ─────────────────────────
#  {"<doer map>": "<label>", ...}: a human raise is refused when a map (its
#  "fallback" chain included) names nobody for the raised values, e.g. FMS -
#  PREPARATION OF BOQ: {"qs_maker_dept": "QS Maker", "qs_checker_dept":
#  "QS Checker"} - neither list names one and the raiser picked none.

# ── tracker_config.raise_prefill / raise_narrow (opt-in) ────────────────
#  raise_prefill {"<field_key>": "<doer map>"}: on the raise form that
#  employee field is filled from the map (its "fallback" chain of other maps,
#  never its "@field:" fallback) as soon as the answers it matches on are
#  chosen, and locked; it is open for a pick only while the lists name
#  nobody.  fms_raise writes the listed person over whatever was posted.
#  raise_narrow {"<field_key>": "<doer map>"}: that select offers only the
#  values the map's rows hold for the other answers it matches on (and is
#  then required); until those answers are chosen it keeps its own options.
#  raise_narrow_none {"<field_key>": "<value>"}: when the answers are chosen
#  but no row lists any value, the field offers (and gets) only that value.
#  FMS - PREPARATION OF BOQ: QS Maker / QS Checker from the QS annexure
#  (department table, else budget-head table); Department narrowed to the
#  departments the budget head is listed under for that project, "NA" for a
#  budget head listed under none.

def _raise_cfg(defn, key):
    v = (defn.get("tracker_config") or {}).get(key)
    return {str(k).strip(): str(m).strip() for k, m in v.items()
            if str(k).strip() and str(m).strip()} if isinstance(v, dict) else {}


def fms_raise_prefill(defn, project, values):
    """{field_key: listed employee code or None} (tracker_config.raise_prefill)."""
    out = {}
    for key, name in _raise_cfg(defn, "raise_prefill").items():
        got = fms_map_doer(defn, name, {"project": project}, values, field_fallback=False)
        if isinstance(got, dict):
            got = got.get("doer")
        out[key] = str(got).strip().upper() if str(got or "").strip() else None
    return out


def fms_narrow_values(spec, rows, values, field_key, project=None):
    """Pure: the distinct values of the map column matched to `field_key`
    among the rows that match every other answer, sorted ([] = no row;
    None = an answer it matches on is not chosen yet / not a match key)."""
    match = spec.get("match") or {}
    col = next((c for c, k in match.items() if str(k).strip() == field_key), None)
    if not col:
        return None
    want = {}
    for c, k in match.items():
        if c == col:
            continue
        if str(k).strip() == "project":
            p = fms_map_project_key(spec, project if project not in (None, "")
                                    else _ctx_value(values or {}, "project"))
            if p is None:
                return None
            want[c] = _map_norm(p)
        else:
            want[c] = _map_norm(_ctx_value(values or {}, str(k).strip()))
    if any(w == "" for w in want.values()):
        return None
    got = {str(r.get(col)).strip() for r in rows or []
           if all(_map_norm(r.get(c)) == w for c, w in want.items())
           and r.get(col) is not None and str(r.get(col)).strip()}
    return sorted(got, key=str.lower)


def fms_raise_narrow(defn, project, values):
    """{field_key: [allowed values] or None (not narrowed yet)}
    (tracker_config.raise_narrow / raise_narrow_none)."""
    out = {}
    none = _raise_cfg(defn, "raise_narrow_none")
    for key, name in _raise_cfg(defn, "raise_narrow").items():
        spec = fms_doer_map_spec(defn, name)
        got = fms_narrow_values(spec, fms_map_rows(spec), _map_values(defn, None, values),
                                key, _map_project({"project": project}, values)) if spec else None
        if got == [] and none.get(key):
            got = [none[key]]
        out[key] = got
    return out


def _apply_raise_prefill(defn, raise_fields, project, values):
    """fms_raise (human): a narrowed answer must be one of its values; a
    prefilled employee field gets the listed person, whatever was posted."""
    labels = {f["field_key"]: f.get("label") or f["field_key"] for f in raise_fields or []}
    for key, allowed in fms_raise_narrow(defn, project, values).items():
        if not allowed:
            continue
        v = str(values.get(key) or "").strip()
        hit = allowed[0] if len(allowed) == 1 else \
            next((a for a in allowed if a.lower() == v.lower()), None)
        if not hit:
            lab = re.sub(r"\s*\(.*\)\s*$", "", str(labels.get(key, key))) or key
            raise FmsError(f"Select {lab}: one of {', '.join(allowed)}.")
        values[key] = hit
    for key, code in fms_raise_prefill(defn, project, values).items():
        if code:
            values[key] = code


def _check_raise_doers(defn, project, values):
    """fms_raise: refuse a human raise a required doer map gives nobody."""
    need = (defn.get("tracker_config") or {}).get("raise_doer_required")
    if not isinstance(need, dict):
        return
    missing = []
    for name, label in need.items():
        got = fms_map_doer(defn, str(name).strip(), {"project": project}, values)
        if isinstance(got, dict):
            got = got.get("doer")
        if not str(got or "").strip():
            missing.append(str(label or name))
    if missing:
        who = " and ".join(missing)
        raise FmsError(f"{who} {'are' if len(missing) > 1 else 'is'} blank: the list names "
                       f"nobody for these details. Select {who} in the form.")


def fms_has_access(defn, emp_code):
    """Shown in this user's sidebar: any role on it, or a doer / pool of any of
    its steps (incl. project-wise doers)."""
    e = str(emp_code or "").strip().upper()
    if not e:
        return False
    if fms_can_view_all(defn, e) or fms_can_raise(defn, e):
        return True
    for st in (defn.get("steps") or {}).values():
        codes = set(_codes(st.get("primary_emp_code"))) | set(_codes(st.get("secondary_emp_codes")))
        for pd in (st.get("project_doers") or {}).values():
            codes |= set(_codes(pd.get("primary_emp_code"))) | set(_codes(pd.get("secondary_emp_codes")))
        if e in codes:
            return True
    # doers named in the table of a 'map' doer rule (read only when such a
    # step exists)
    for st in (defn.get("steps") or {}).values():
        for map_ref in fms_step_map_refs(st):
            spec = fms_doer_map_spec(defn, map_ref)
            if spec:
                rows = fms_map_rows(spec)
                if e in fms_map_codes(spec, rows) or e in fms_map_backup_codes(spec, rows):
                    return True
    # Whoever holds a pending task right now. A 'field' doer rule names the
    # doer per task (Purchase: A1 allocates each requisition to a purchase
    # executive, P4A / P6 / P7 ... go to that person), so no step lists them
    # and the FMS was missing from their sidebar (Susmita Ghosh, Prabir Dey
    # Roy, Anita Sahoo, Priya Kalwar; 12-Nov-2026). Read only when such a step
    # exists.
    if any(str(st.get("doer_rule") or "") == "field" for st in (defn.get("steps") or {}).values()):
        if e in fms_current_doers(defn):
            return True
    return False


_CUR_DOERS = {}          # task_db -> (loaded_at, {emp codes})


def fms_current_doers(defn):
    """Emp codes holding a pending, visible task of defn (actual doer column),
    cached 120 s per schema; empty on any error so the sidebar never breaks."""
    db = defn.get("task_db")
    if not db:
        return set()
    hit = _CUR_DOERS.get(db)
    if hit and _time.time() - hit[0] < 120:
        return hit[1]
    cols = set((defn.get("cols") or {}).get("tasks") or ())
    doer = next((c for c in ("actual_emp_code", "actual_emp_id") if c in cols), None)
    out = set()
    if doer and "status" in cols:
        view = " AND is_view = 1" if "is_view" in cols else ""
        conn = None
        try:
            conn = _conn(REG)
            with conn.cursor() as cur:
                cur.execute(f"""SELECT DISTINCT `{doer}` AS c FROM {_qt(defn, 'tasks')}
                                 WHERE status = 'Pending'{view} AND `{doer}` IS NOT NULL""")
                for r in cur.fetchall():
                    out |= set(_codes(r.get("c")))
        except Exception:
            out = set()
        finally:
            if conn:
                try: conn.close()
                except Exception: pass
    _CUR_DOERS[db] = (_time.time(), out)
    return out


# ══════════════════════════════════════════════════════════════════════════
#  TASK READS
# ══════════════════════════════════════════════════════════════════════════

def _norm_task(defn, row):
    """Engine-named view of a tasks row (raw row kept under 'raw')."""
    if not row:
        return None
    t = {n: _get(defn, "tasks", row, n) for n in COLUMN_VARIANTS}
    t["raw"] = row
    if t["task_name"] in (None, ""):
        name = fms_display_name(defn, row)
        if name:
            t["task_name"] = name
    return t


def fms_display_name(defn, row):
    """tracker_config.display_name_template (e.g. "{supplier_name} – {query_type}")
    filled from a tasks row: the shown task name of a schema with no
    task_name column (opt-in; '' when not set)."""
    tpl = str((defn.get("tracker_config") or {}).get("display_name_template") or "").strip()
    if not tpl or not row:
        return ""
    ctx = {k: ("" if v is None else str(v)) for k, v in row.items()}
    try:
        return tpl.format_map(_SafeDict(ctx)).strip()
    except Exception:
        return ""


def _fetch_task(cur, defn, task_id, lock=False, visible_only=True):
    tid = _col(defn, "tasks", "task_id") or "task_id"
    vis = _col(defn, "tasks", "is_view")
    where = f"`{tid}` = %s" + (f" AND `{vis}` = 1" if vis and visible_only else "")
    cur.execute(f"SELECT * FROM {_qt(defn, 'tasks')} WHERE {where}"
                + (" FOR UPDATE" if lock else ""), (task_id,))
    return _norm_task(defn, cur.fetchone())


def _task_values(cur, defn, task_id):
    """{field_key: latest value} for a task, its split parent's answers first."""
    cur.execute("""SELECT field_key, value, file_path FROM alcovedb_2024.fms_task_value
                    WHERE task_db = %s AND task_id = %s AND is_view = 1 ORDER BY id""",
                (defn["task_db"], task_id))
    rows = cur.fetchall()
    out = {}
    parent = next((r["value"] for r in rows if r["field_key"] == "__parent"), None)
    if parent and str(parent).isdigit():
        out.update(_task_values(cur, defn, int(parent)))
    for r in rows:
        out[r["field_key"]] = r["value"] if r["value"] is not None else r["file_path"]
    return out


def _task_version(cur, defn, task_id):
    cur.execute("""SELECT version FROM alcovedb_2024.fms_task_version
                    WHERE task_db = %s AND task_id = %s""", (defn["task_db"], task_id))
    r = cur.fetchone()
    return r["version"] if r else None


def _tu_key(defn):
    """(task id column, from_stage column) of task_updates under the
    column_map (parallel schemas key their rows by parallel_id)."""
    return (_col(defn, "task_updates", "task_id") or "task_id",
            _col(defn, "task_updates", "from_stage") or "from_stage")


def _anchor_time(cur, defn, task_id, step_code):
    at = _col(defn, "task_updates", "actual_time")
    if not at or not step_code or str(step_code).startswith("@"):
        return None
    tu_id, tu_from = _tu_key(defn)
    cur.execute(f"""SELECT MAX(`{at}`) AS t FROM {_qt(defn, 'task_updates')}
                     WHERE `{tu_id}` = %s AND `{tu_from}` = %s""", (task_id, step_code))
    return (cur.fetchone() or {}).get("t")


def _left_before(cur, defn, task_id, step_code):
    """True when task_updates already has a row leaving `step_code` for this
    task (it is being left again: a rework loop)."""
    if not task_id or not step_code or not (defn.get("cols") or {}).get("task_updates"):
        return False
    tu_id, tu_from = _tu_key(defn)
    cur.execute(f"""SELECT COUNT(*) AS n FROM {_qt(defn, 'task_updates')}
                     WHERE `{tu_id}` = %s AND `{tu_from}` = %s""", (task_id, step_code))
    return int((cur.fetchone() or {}).get("n") or 0) > 0


def _route_values(defn, raw, values):
    """Form values a condition's "field" reads: the answers of every form
    field that fills a tasks column (from the row), overlaid by the
    fms_task_value answers / the values being submitted."""
    out = {}
    raw = raw or {}
    for fields in (defn.get("forms") or {}).values():
        for f in fields:
            col = f.get("task_column")
            if col and col in raw and raw[col] is not None and str(raw[col]).strip() != "":
                out[f["field_key"]] = raw[col]
    out.update({k: v for k, v in (values or {}).items() if not str(k).startswith("__")})
    return out


def _route_ctx(defn, task, values, raiser=None, from_stage=None):
    """fms_route_context for a task row (or, at raise, for the raiser /
    form values).  The active-HOD list is read only when some condition of
    this FMS mentions 'HOD'."""
    task = task or {}
    hods = fms_active_hods() if defn.get("cond_uses_hod") else None
    return fms_route_context(
        raiser=raiser if raiser is not None else task.get("created_by"),
        from_stage=from_stage if from_stage is not None else task.get("from_stage"),
        project=task.get("project"),
        values=_route_values(defn, task.get("raw"), values), hods=hods,
        source=(values or {}).get("__source"))


def _store_values(cur, defn, task_id, step_code, values, files, emp_code):
    for k, v in (values or {}).items():
        if v is None or str(v).strip() == "":
            continue
        cur.execute("""INSERT INTO alcovedb_2024.fms_task_value
                         (task_db, task_id, step_code, field_key, value, emp_code)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (defn["task_db"], task_id, step_code, str(k)[:80], str(v), emp_code))
    # tracker_config.attachment_to_values: the generic attachment is kept here
    # too, for a schema whose task_updates has no attachment column (opt-in).
    keep_att = bool((defn.get("tracker_config") or {}).get("attachment_to_values"))
    for k, path in (files or {}).items():
        if (k == "attachment" and not keep_att) or not path:
            continue
        cur.execute("""INSERT INTO alcovedb_2024.fms_task_value
                         (task_db, task_id, step_code, field_key, file_path, emp_code)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (defn["task_db"], task_id, step_code, str(k)[:80], str(path)[:500], emp_code))


# Columns a step form's task_column may never overwrite (the engine owns them).
_ENGINE_OWNED = ("task_id", "update_id", "current_stage", "from_stage", "status", "is_view",
                 "project", "parent_task_id", "created_by", "created_at", "pool", "actual_doer",
                 "allocate_code", "submit_by", "submit_time", "actual_time", "planned_end_time")


def fms_step_task_columns(defn, form_id, values, files=None):
    """{tasks column: value} a STEP form's answers write onto the task row
    (fields with a task_column), minus the columns the engine owns.  Only
    answered fields count.  1st_planned_end_time is writable here only with
    tracker_config.preserve_first_planned."""
    owned = set()
    for name in _ENGINE_OWNED:
        owned |= set(_cols_for(defn, "tasks", name))
    if not (defn.get("tracker_config") or {}).get("preserve_first_planned"):
        owned |= set(_cols_for(defn, "tasks", "first_planned_end_time"))
    out = {}
    for col, v in _field_task_columns(defn, form_id, values, files).items():
        if col not in owned and v is not None and str(v).strip() != "":
            out[col] = v
    return out


def fms_step_prefill(fields, raw):
    """{"f_<field_key>": current value} for step-form fields that fill a
    tasks column, so a task sent back to that step shows what it holds
    (e.g. the WO number at P8 after P9 returns it).  Pure."""
    out = {}
    for f in fields or []:
        col = f.get("task_column")
        v = (raw or {}).get(col) if col else None
        if v is None or str(v).strip() == "":
            continue
        if isinstance(v, datetime):
            v = v.strftime("%Y-%m-%dT%H:%M") if f.get("type") == "datetime" else v.strftime("%Y-%m-%d")
        elif isinstance(v, date):
            v = v.isoformat()
        out["f_" + f["field_key"]] = str(v)
    return out


def fms_column_read_only(field):
    """Pure: the field's task_column is read, never written
    (validation {"task_column_read_only": true})."""
    val = (field or {}).get("validation")
    return isinstance(val, dict) and bool(val.get("task_column_read_only"))


def _field_task_columns(defn, form_id, values, files=None):
    """{tasks column: value} for form fields that fill a tasks column.  A file
    field's column gets the stored path from `files` (e.g. the invoice into
    tasks.invoice_attachment_path).  A field whose validation says
    "task_column_read_only": true only READS its column (shown / pre-filled
    from it, e.g. the old rows' file name) and keeps its answer in
    fms_task_value alone (opt-in: a column too short for the engine's
    stored path)."""
    out = {}
    for f in defn["forms"].get(int(form_id or 0), []):
        col = f.get("task_column")
        if not col or fms_column_read_only(f):
            continue
        k = f["field_key"]
        if f.get("type") == "file":
            if (files or {}).get(k):
                out[col] = files[k]
        elif k in (values or {}):
            out[col] = values[k]
    return out


# ══════════════════════════════════════════════════════════════════════════
#  WRITES
# ══════════════════════════════════════════════════════════════════════════

def _enter_step(cur, defn, task, step_code, now, values, created_at, via=None, rework_from=None):
    """(doer, pool, deadline) for a task entering step_code.  `via` = the
    arrow it comes along (arrow TAT); `rework_from` = the step it leaves
    (rework TAT when that step had been left before); the slot for the
    calendar_days / month_day / floor rules comes from values / task name."""
    st = defn["steps"][step_code]
    tid = task.get("task_id") if task else None
    parent = (values or {}).get("__parent")
    lk = _db_lookups(cur, defn, tid, int(parent) if str(parent or "").isdigit() else None)
    doer, pool = fms_assignees(st, task or {}, values, lk)
    if not doer and (st.get("doer_rule") or "").lower() == "project":
        # No fallback person under 'project': say why instead of writing a
        # task nobody owns.
        proj = str((task or {}).get("project") or (values or {}).get("project") or "").strip()
        raise FmsError(f"Step {step_code} has no doer for project “{proj or '-'}”"
                       + (" with this Budget Head / Department: the mapping table names nobody for it."
                          if proj else ".")
                       + " Choose another, or ask the FMS owner to complete the mapping.")
    if (st.get("deadline_rule") or "").lower() == "field_date":
        anchor = fms_field_date_value(defn, st.get("deadline_anchor_step"), task, values)
    else:
        anchor = _anchor_time(cur, defn, tid, st.get("deadline_anchor_step")) if tid else None
    slot = fms_task_slot(values, (task or {}).get("task_name"), created_at)
    # Rework TAT: only looked up when the step has one (opt-in).
    rework = bool(rework_from and tid and st.get("rework_tat_value") is not None
                  and _left_before(cur, defn, tid, rework_from))
    deadline, _how = fms_enter_deadline(defn, step_code, now, via=via, rework=rework,
                                        created_at=created_at, anchor_time=anchor, slot=slot)
    return doer, pool, deadline


def _write_update(cur, defn, task_id, task_name, project, frm, to, decision,
                  remark, attachment, planned, now, submitter, left_doer, next_doer,
                  prev_submit=None, prev_submit_time=None, parent=None):
    """One task_updates row, the way the coded FMS write it:
    planned_end_time = the deadline of the step being LEFT, actual_time = now,
    submit_by = whoever clicked, actual_doer = the doer of the step left,
    allocate_code = the doer of the step entered, pool = submitter.
    `parent` fills the parent_task_id column where the schema has one (read
    from the tasks row when not given)."""
    if parent in (None, "") and _cols_for(defn, "task_updates", "parent_task_id"):
        pcol = _col(defn, "tasks", "parent_task_id")
        if pcol:
            tid = _col(defn, "tasks", "task_id") or "task_id"
            cur.execute(f"SELECT `{pcol}` AS p FROM {_qt(defn, 'tasks')} WHERE `{tid}` = %s",
                        (task_id,))
            parent = (cur.fetchone() or {}).get("p")
    pairs = _assign(defn, "task_updates", {
        "task_id": task_id, "task_name": task_name or "", "from_stage": frm,
        "to_stage": to, "decision": decision, "remark": remark or "",
        "attachment_path": attachment or None, "planned_end_time": planned,
        "actual_time": now, "submit_by": submitter, "pool": submitter,
        "actual_doer": left_doer or None, "allocate_code": next_doer or None,
        **({"project": project} if project else {}), "fms_name": defn["title"],
        "last_submit_time": prev_submit_time, "previous_id": prev_submit,
        **({"parent_task_id": parent} if parent not in (None, "") else {}),
    })
    # tracker_config.next_update_id (opt-in): a task_updates whose update_id
    # is NOT NULL without auto_increment (fms_exit_process_annex) gets
    # MAX(update_id) + 1, as its coded FMS wrote it.
    ucol = _col(defn, "task_updates", "update_id")
    if (defn.get("tracker_config") or {}).get("next_update_id") and ucol \
            and ucol not in {c for c, _ in pairs}:
        cur.execute(f"SELECT COALESCE(MAX(`{ucol}`), 0) + 1 AS n FROM {_qt(defn, 'task_updates')}")
        pairs = [(ucol, int((cur.fetchone() or {}).get("n") or 1))] + pairs
    _insert(cur, defn["task_db"], _tbl(defn, "task_updates"), pairs)


def _create_task(cur, defn, *, task_name, project, step_code, from_code, now, created_at,
                 raiser, values, remark, attachment, details=None, extra_cols=None,
                 parent=None, via=None):
    """INSERT a tasks row at step_code + its fms_task_version row.  Returns
    (task_id, doer, deadline).  The project column only ever gets `project`
    (already checked against fms_project / the FMS's project_values): a form
    field mapped onto that column is ignored here."""
    doer, pool, deadline = _enter_step(cur, defn, {"created_by": raiser, "project": project,
                                                   "task_name": task_name}, step_code,
                                       now, values, created_at, via=via)
    st = defn["steps"][step_code]
    proj_cols = set(_cols_for(defn, "tasks", "project"))
    extra_cols = {k: v for k, v in (extra_cols or {}).items() if k not in proj_cols}
    fp = {"first_planned_end_time": deadline}
    if (defn.get("tracker_config") or {}).get("preserve_first_planned"):
        # A raise-form field mapped onto 1st_planned_end_time fills it (a bare
        # date gets tracker_config.first_planned_time, default 18:30).
        for c in _cols_for(defn, "tasks", "first_planned_end_time"):
            v = extra_cols.get(c)
            if v not in (None, ""):
                extra_cols[c] = fms_first_planned_value(v, defn["tracker_config"].get("first_planned_time"))
                fp = {}
    pairs = _assign(defn, "tasks", {
        "task_name": task_name, "current_stage": step_code, "from_stage": from_code,
        "status": "Pending", "remark": remark or "", "attachment_path": attachment or None,
        "planned_end_time": deadline, **fp,
        "pool": pool, "actual_doer": doer, "allocate_code": doer,
        "created_by": raiser, "submit_by": raiser, "created_at": created_at,
        **({"project": project} if project else {}), "task_details": details or st.get("title") or "",
        "fms_name": defn["title"], "location": st.get("location") or "Office",
        "pc_update_stage": None, "is_view": 1,
        **({"parent_task_id": parent} if parent not in (None, "") else {}),
    }, raw=extra_cols)
    task_id = _insert(cur, defn["task_db"], _tbl(defn, "tasks"), pairs)
    cur.execute("""INSERT INTO alcovedb_2024.fms_task_version (task_db, task_id, fms_id, version)
                   VALUES (%s, %s, %s, %s)""",
                (defn["task_db"], task_id, defn["fms_id"], defn["version"]))
    if (st.get("doer_rule") or "") == "round_robin":
        _store_values(cur, defn, task_id, step_code, {"__rr": doer}, None, raiser)
    return task_id, doer, deadline


def _first_planned(defn, value):
    """The 1st_planned_end_time write of a move / finish: none at all with
    tracker_config.preserve_first_planned (the raise-form value stays)."""
    if (defn.get("tracker_config") or {}).get("preserve_first_planned"):
        return {}
    return {"first_planned_end_time": value}


def fms_first_planned_value(v, at=None):
    """A form answer for 1st_planned_end_time as a datetime: 'YYYY-MM-DD'
    gets the time `at` (default 18:30); 'YYYY-MM-DD HH:MM' / 'T' kept."""
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime.combine(v, _as_time(at) or CLOSE_WEEKDAY)
    s = str(v).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s[:19] if fmt.endswith("%S") else s[:16], fmt)
        except ValueError:
            pass
    d = _as_date(s)
    if not d:
        raise FmsError(f"“{v}” is not a date.")
    return datetime.combine(d, _as_time(at) or CLOSE_WEEKDAY)


def _move_task(cur, defn, task, to_code, now, values, submitter, remark, attachment,
               decision, created_at, via=None):
    """Advance an existing task into to_code (a work step)."""
    frm = task["current_stage"]
    doer, pool, deadline = _enter_step(cur, defn, task, to_code, now, values, created_at,
                                       via=via, rework_from=frm)
    _write_update(cur, defn, task["task_id"], task["task_name"], task["project"], frm, to_code,
                  decision, remark, attachment, task["planned_end_time"], now, submitter,
                  task["actual_doer"], doer, task.get("submit_by"), task.get("submit_time"))
    st = defn["steps"][to_code]
    _update_task(cur, defn, task["task_id"], _assign(defn, "tasks", {
        "current_stage": to_code, "from_stage": frm, "status": "Pending",
        "planned_end_time": deadline, **_first_planned(defn, deadline),
        "pool": pool, "actual_doer": doer, "allocate_code": doer,
        "submit_by": submitter, "submit_time": now, "actual_time": now,
        "task_details": st.get("title") or task.get("task_details") or "",
        "location": st.get("location") or "Office",
        **_remark_to_task(defn, remark),
    }))
    if (st.get("doer_rule") or "") == "round_robin":
        _store_values(cur, defn, task["task_id"], to_code, {"__rr": doer}, None, submitter)
    return doer, deadline


def _remark_to_task(defn, remark):
    """tracker_config.remark_to_task: a submit's remark also goes to the
    tasks row's remark column (the Milaap answer the vendor app shows).
    Opt-in; a blank remark leaves the column as it is."""
    if (defn.get("tracker_config") or {}).get("remark_to_task") and str(remark or "").strip():
        return {"remark": remark}
    return {}


def _finish_task(cur, defn, task, end_code, now, submitter, remark, attachment, decision,
                 status="Completed"):
    to = end_code or status
    # tracker_config.history_end_stage: the to_stage a finishing task_updates
    # row records (Milaap's old rows say 'Done' while tasks end at
    # 'Completed'). Opt-in; the tasks row still gets `to`.
    hist_to = (str((defn.get("tracker_config") or {}).get("history_end_stage") or "").strip()
               if status == "Completed" else "") or to
    _write_update(cur, defn, task["task_id"], task["task_name"], task["project"],
                  task["current_stage"], hist_to, decision, remark, attachment,
                  task["planned_end_time"], now, submitter, task["actual_doer"], None,
                  task.get("submit_by"), task.get("submit_time"))
    # A completed task's deadline is when it completed (as the coded FMS do).
    _update_task(cur, defn, task["task_id"], _assign(defn, "tasks", {
        "current_stage": to, "from_stage": task["current_stage"], "status": status,
        "planned_end_time": now, **_first_planned(defn, now), **_remark_to_task(defn, remark),
        "submit_by": submitter, "submit_time": now, "actual_time": now,
    }))


def _cancel_row(cur, defn, task, attachment, remark, emp_code):
    """APP.py _fms_cancel_one, on the engine's mapped columns."""
    vis = _col(defn, "tasks", "is_view")
    st = _col(defn, "tasks", "status")
    tid = _col(defn, "tasks", "task_id") or "task_id"
    sets = ", ".join(x for x in [f"`{vis}` = 0" if vis else "",
                                 f"`{st}` = 'Cancelled'" if st else ""] if x)
    if sets:
        cur.execute(f"""UPDATE {_qt(defn, 'tasks')} SET {sets}
                         WHERE `{tid}` = %s{f' AND `{vis}` = 1' if vis else ''}""",
                    (task["task_id"],))
    cur.execute(f"""INSERT INTO {CANCEL_TABLE}
                      (source_db, task_id, prev_status, prev_stage, attachment_path,
                       remark, cancelled_by, cancelled_by_emp_code, cancelled_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
                (defn["task_db"], str(task["task_id"]), task.get("status"),
                 # attachment_path is NOT NULL: a cancel without a file stores ""
                 # (a NULL here failed every attachment-less Cancel with a 500).
                 task.get("current_stage"), attachment or "", (remark or "")[:1000],
                 emp_code, emp_code))


def _children(cur, defn, parent_id):
    cur.execute("""SELECT DISTINCT task_id FROM alcovedb_2024.fms_task_value
                    WHERE task_db = %s AND field_key = '__parent' AND value = %s AND is_view = 1""",
                (defn["task_db"], str(parent_id)))
    return [int(r["task_id"]) for r in cur.fetchall()]


def _apply_plan(cur, defn, task, plan, now, values, submitter, remark, attachment,
                created_at, post_commit):
    """Carry out a plan from fms_next_step / fms_first_step on `task`.
    Returns a short human message."""
    for code in plan.get("links") or []:
        if fms_xfms_kind(defn["steps"].get(code)) == "return":
            # The mark the source's release reads (newer than its __linked):
            # written with the move, so a lost post-commit is recovered by
            # fms_await_recheck on the source FMS.
            _store_values(cur, defn, task["task_id"], code, {"__return": code}, None, submitter)
        post_commit.append(("link", code, task["task_id"]))
    kind, decision = plan["kind"], plan.get("decision")
    if kind == "move":
        doer, deadline = _move_task(cur, defn, task, plan["to"], now, values, submitter,
                                    remark, attachment, decision, created_at, via=plan.get("via"))
        return f"moved to {plan['to']} ({doer or 'unassigned'}, due {deadline:%d-%b %H:%M})"
    if kind == "end":
        status = plan.get("status") or "Completed"
        _finish_task(cur, defn, task, plan.get("to"), now, submitter, remark, attachment, decision,
                     status=status)
        if _is_linked_child(defn, values):
            post_commit.append(("await_check", None, task["task_id"]))
        return "returned" if status == RETURNED_STATUS else "completed"
    if kind == "legacy":
        # A return node's __legacy: an old single-row task goes back into a
        # step of the sibling definition on the SAME schema (stage_scope);
        # its doer / TAT are that step's.
        sdefn = fms_def(plan.get("fms") or "")
        if not sdefn or sdefn.get("task_db") != defn.get("task_db") \
                or plan["to"] not in sdefn["steps"]:
            raise FmsError(f"Cannot send task #{task['task_id']} back to {plan.get('fms')} "
                           f"step {plan['to']}: not a step of an FMS on this schema.")
        doer, deadline = _move_task(cur, sdefn, task, plan["to"], now, values, submitter,
                                    remark, attachment, decision, created_at,
                                    via=plan.get("via"))
        return (f"sent back to {sdefn['title']} step {plan['to']} "
                f"({doer or 'unassigned'}, due {deadline:%d-%b %H:%M})")
    if kind == "handoff":
        # Handed over to another FMS (post-commit "link"); this task waits at
        # the link step with nobody assigned until the target returns it or
        # finishes (_handoff_release).  __waiting opens the episode the
        # hand-off's __linked closes.
        _write_update(cur, defn, task["task_id"], task["task_name"], task["project"],
                      task["current_stage"], plan["to"], decision, remark, attachment,
                      task["planned_end_time"], now, submitter, task["actual_doer"], None,
                      task.get("submit_by"), task.get("submit_time"))
        _update_task(cur, defn, task["task_id"], _assign(defn, "tasks", {
            "current_stage": plan["to"], "from_stage": task["current_stage"],
            "status": defn.get("wait_status") or WAITING_STATUS,
            "pool": "", "actual_doer": "", "allocate_code": "",
            "submit_by": submitter, "submit_time": now, "actual_time": now,
            "task_details": (defn["steps"][plan["to"]].get("title") or task.get("task_details") or ""),
        }))
        _store_values(cur, defn, task["task_id"], plan["to"], {"__waiting": plan["to"]}, None, submitter)
        target = defn["steps"][plan["to"]].get("link_fms_key") or "?"
        return f"handed over to {target}; waiting at {plan['to']} for its return"
    if kind == "cancel":
        _write_update(cur, defn, task["task_id"], task["task_name"], task["project"],
                      task["current_stage"], "Cancelled", decision, remark, attachment,
                      task["planned_end_time"], now, submitter, task["actual_doer"], None)
        _cancel_row(cur, defn, task, attachment, remark, submitter)
        for cid in _children(cur, defn, task["task_id"]):
            child = _fetch_task(cur, defn, cid, lock=True)
            if child and child["status"] not in DONE_STATUSES:
                _cancel_row(cur, defn, child, attachment, f"Parent #{task['task_id']} cancelled. "
                            + (remark or ""), submitter)
        post_commit.append(("join_check", None, task["task_id"]))
        if _is_linked_child(defn, values):
            post_commit.append(("await_check", None, task["task_id"]))
        return "cancelled"
    if kind == "await":
        # Held at the join until the tasks the awaited links raise in the
        # other FMS are finished (_await_check); nobody is assigned.
        _write_update(cur, defn, task["task_id"], task["task_name"], task["project"],
                      task["current_stage"], plan["to"], decision, remark, attachment,
                      task["planned_end_time"], now, submitter, task["actual_doer"], None,
                      task.get("submit_by"), task.get("submit_time"))
        _update_task(cur, defn, task["task_id"], _assign(defn, "tasks", {
            "current_stage": plan["to"], "from_stage": task["current_stage"],
            "status": defn.get("wait_status") or WAITING_STATUS,
            "pool": "", "actual_doer": "", "allocate_code": "",
            "submit_by": submitter, "submit_time": now, "actual_time": now,
        }))
        return f"waiting at {plan['to']} for the linked tasks"
    if kind == "split":
        made = []
        for b in plan["branches"]:
            cv = {"__parent": str(task["task_id"]), "__split": plan["to"]}
            cproj = fms_split_child_project(defn, task["project"], b.get("branch"))
            cid, cdoer, _ = _create_task(
                cur, defn, task_name=task["task_name"], project=cproj,
                step_code=b["to"], from_code=plan["to"], now=now, created_at=created_at,
                raiser=task.get("created_by") or submitter, values={**(values or {}), **cv},
                remark=remark, attachment=attachment, via=b.get("via"))
            _store_values(cur, defn, cid, plan["to"], cv, None, submitter)
            _write_update(cur, defn, cid, task["task_name"], cproj, plan["to"],
                          b["to"], None, remark, None, now, now, submitter, None, cdoer)
            for code in b.get("links") or []:
                post_commit.append(("link", code, cid))
            made.append(f"#{cid} at {b['to']}")
        # The parent waits at the join with nobody assigned.
        _write_update(cur, defn, task["task_id"], task["task_name"], task["project"],
                      task["current_stage"], plan["join"], decision, remark, attachment,
                      task["planned_end_time"], now, submitter, task["actual_doer"], None)
        _update_task(cur, defn, task["task_id"], _assign(defn, "tasks", {
            "current_stage": plan["join"], "from_stage": task["current_stage"],
            "status": WAITING_STATUS, "pool": "", "actual_doer": "", "allocate_code": "",
            "submit_by": submitter, "submit_time": now, "actual_time": now,
        }))
        return "split into " + ", ".join(made)
    if kind == "join":
        _finish_task(cur, defn, task, plan["to"], now, submitter, remark, attachment, decision)
        post_commit.append(("join_check", None, task["task_id"]))
        return f"branch finished at {plan['to']}"
    raise FmsError(f"Unknown plan {kind}.")


def _join_check(cur, defn, child_id, now):
    """After a child finished/cancelled: when every sibling is done, move the
    parent on from its join.  Runs inside the caller's transaction."""
    cur.execute("""SELECT value FROM alcovedb_2024.fms_task_value
                    WHERE task_db = %s AND task_id = %s AND field_key = '__parent' AND is_view = 1
                    ORDER BY id DESC LIMIT 1""", (defn["task_db"], child_id))
    r = cur.fetchone()
    if not r or not str(r["value"]).isdigit():
        return None
    return _join_release(cur, defn, int(r["value"]), now)


def _join_release(cur, defn, parent_id, now):
    """Move split parent `parent_id` on from its join when it waits there
    and every visible child is finished.  Returns (message, post_commit) or
    None.  Runs inside the caller's transaction."""
    parent = _fetch_task(cur, defn, parent_id, lock=True)
    if not parent or parent["status"] != WAITING_STATUS:
        return None
    for cid in _children(cur, defn, parent["task_id"]):
        c = _fetch_task(cur, defn, cid, visible_only=False)
        vis = _col(defn, "tasks", "is_view")
        hidden = vis and c and str(c["raw"].get(vis)) == "0"
        if c and not hidden and c["status"] not in DONE_STATUSES:
            return None
    pvals = _task_values(cur, defn, parent["task_id"])
    is_child = "__parent" in pvals
    ctx = _route_ctx(defn, parent, pvals)
    code = parent["current_stage"]
    plan = _walk(defn, _default_next(defn, code, ctx), is_child, ctx=ctx, via=(code, ""))
    plan.update(decision=None)
    post = []
    msg = _apply_plan(cur, defn, parent, plan, now, pvals, "SYSTEM",
                      "All parallel branches finished.", None,
                      parent["created_at"] or now, post)
    return msg, post


# ── cross-FMS await (a parent held at a join for tasks its links raised) ──

_SOURCE_RE = re.compile(r"^([A-Za-z0-9_]{1,80})#(\d+)$")


def _is_linked_child(defn, values):
    """Could finishing this task release a parent waiting in another FMS?
    (raised by a link — fms_task_value __source "<fms_key>#<id>" — or a
    schema whose parent_task_id column points at tracker_config.parent_fms)."""
    return bool(_SOURCE_RE.match(str((values or {}).get("__source") or ""))
                or (defn.get("parent_fms") and _cols_for(defn, "tasks", "parent_task_id")))


def fms_await_ready(children):
    """Pure: children = [{"status", "hidden"}] of the tasks a waiting parent
    awaits; True when there is at least one and every one is finished
    (status Completed / Cancelled / Done, or soft-deleted)."""
    kids = list(children or [])
    return bool(kids) and all(bool(c.get("hidden")) or str(c.get("status") or "") in DONE_STATUSES
                              for c in kids)


def _link_literals(step):
    """The literal ("=X") values of a link step's mapping."""
    out = {}
    for k, v in ((step or {}).get("link_mapping") or {}).items():
        if not str(k).startswith("__") and isinstance(v, str) and v.startswith("="):
            out[k] = v[1:]
    return out


def _link_entry(link_step, tdefn):
    """The work step a link raises its task at in the target FMS (first
    step for the link's literal values), or None."""
    lits = _link_literals(link_step)
    try:
        plan = fms_first_step(tdefn, fms_route_context(project=lits.get("project"), values=lits))
        return plan.get("to") if plan.get("kind") == "move" else None
    except FmsError:
        return None


def _awaited_children(cur, pdefn, parent):
    """[{"fms_key", "task_id", "status", "hidden"}] the parent awaits: the
    tasks its awaited links raised (fms_task_value __linked), plus — for a
    parent of the old code, which has no __linked — the rows of each
    awaited link's target whose parent_task_id column holds the parent's id
    and that entered at the link's entry step."""
    pid = parent["task_id"]
    awaited = {c: s for c, s in pdefn["steps"].items() if fms_link_awaits(s)}
    found = {}
    cur.execute("""SELECT step_code, value FROM alcovedb_2024.fms_task_value
                    WHERE task_db = %s AND task_id = %s AND field_key = '__linked' AND is_view = 1""",
                (pdefn["task_db"], pid))
    for r in cur.fetchall():
        m = _SOURCE_RE.match(str(r.get("value") or ""))
        if m and r.get("step_code") in awaited:
            found[(m.group(1), int(m.group(2)))] = True
    for code, st in awaited.items():
        tkey = st.get("link_fms_key")
        tdef = fms_def(tkey) if tkey else None
        pcol = _col(tdef, "tasks", "parent_task_id") if tdef else None
        if not pcol:
            continue
        entry = _link_entry(st, tdef)
        if not entry:
            continue
        tid = _col(tdef, "tasks", "task_id") or "task_id"
        cur_c = _col(tdef, "tasks", "current_stage") or "current_stage"
        tu_id, tu_from = _tu_key(tdef)
        tu_to = _col(tdef, "task_updates", "to_stage") or "to_stage"
        order = _col(tdef, "task_updates", "update_id") or _col(tdef, "task_updates", "actual_time")
        has_tu = bool((tdef.get("cols") or {}).get("task_updates"))
        sub = (f"""(SELECT u.`{tu_from}` FROM {_qt(tdef, 'task_updates')} u
                     WHERE u.`{tu_id}` = t.`{tid}` {f'ORDER BY u.`{order}`' if order else ''} LIMIT 1) AS _f,
                   (SELECT u.`{tu_to}` FROM {_qt(tdef, 'task_updates')} u
                     WHERE u.`{tu_id}` = t.`{tid}` {f'ORDER BY u.`{order}`' if order else ''} LIMIT 1) AS _t"""
               if has_tu else "NULL AS _f, NULL AS _t")
        cur.execute(f"""SELECT t.`{tid}` AS _id, t.`{cur_c}` AS _cur, {sub}
                          FROM {_qt(tdef, 'tasks')} t WHERE t.`{pcol}` = %s""", (pid,))
        starts = _start_codes(tdef)
        for r in cur.fetchall():
            first = str(r.get("_f") or "").strip()
            if first and first in starts:
                first = str(r.get("_t") or "").strip()
            if (first or str(r.get("_cur") or "").strip()) == entry:
                found[(tkey, int(r["_id"]))] = True
    out = []
    for (key, tid) in found:
        tdef = fms_def(key)
        row = _fetch_task(cur, tdef, tid, visible_only=False) if tdef else None
        vis = _col(tdef, "tasks", "is_view") if tdef else None
        hidden = bool(row is None or (vis and str(row["raw"].get(vis)) == "0"))
        out.append({"fms_key": key, "task_id": tid, "status": (row or {}).get("status"),
                    "hidden": hidden})
    return out


def _await_check(defn, child_id, now):
    """After a linked task finished / was cancelled: when its parent (other
    FMS) waits at a join and every task it awaits is finished, move the
    parent on.  Returns (parent_defn, message, post_commit) or None."""
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            child = _fetch_task(cur, defn, child_id, visible_only=False)
            if not child:
                return None
            vals = _task_values(cur, defn, child_id)
            m = _SOURCE_RE.match(str(vals.get("__source") or ""))
            if m:
                pkey, pid = m.group(1), int(m.group(2))
            elif defn.get("parent_fms") and str(child.get("parent_task_id") or "").isdigit():
                pkey, pid = defn["parent_fms"], int(child["parent_task_id"])
            else:
                return None
            res = _await_release(cur, pkey, pid, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return res


def _await_release(cur, pkey, pid, now, emp="SYSTEM"):
    """Move parent `pkey`#`pid` on from its await join when every awaited
    task is finished, or from a waiting cross-FMS hand-off when its target
    returned it / finished (inside the caller's transaction; the parent row
    is locked FOR UPDATE, so two releases never both move it).  Returns
    (parent_defn, message, post_commit) or None."""
    base = fms_def(pkey)
    if not base:
        return None
    ver = _task_version(cur, base, pid)
    pdefn = base if ver in (None, base["version"]) else (fms_def(pkey, ver) or base)
    parent = _fetch_task(cur, pdefn, pid, lock=True)
    if not parent:
        return None
    code = str(parent["current_stage"] or "").strip()
    st = pdefn["steps"].get(code)
    if fms_link_waits(st):
        return _handoff_release(cur, pdefn, parent, now, emp)
    waiting = {WAITING_STATUS, pdefn.get("wait_status") or WAITING_STATUS} \
        | set(pdefn.get("waiting_statuses") or ())
    if not st or st["type"] != "join" or parent["status"] not in waiting:
        return None
    if not fms_await_ready(_awaited_children(cur, pdefn, parent)):
        return None
    pvals = _task_values(cur, pdefn, pid)
    ctx = _route_ctx(pdefn, parent, pvals)
    plan = _walk(pdefn, _default_next(pdefn, code, ctx), False, seen={code}, ctx=ctx,
                 via=(code, ""))
    plan.update(decision=None)
    post = []
    msg = _apply_plan(cur, pdefn, parent, plan, now, pvals, "SYSTEM",
                      "All linked tasks finished.", None, parent["created_at"] or now, post)
    return pdefn, msg, post


def fms_await_recheck(fms_key, task_id=None):
    """Re-check parents waiting at an await join (one task, or every task of
    the FMS sitting at a join in a waiting status) and release those whose
    linked tasks are all finished — for parents whose children finished
    before the engine ran (e.g. Sangam BAS main 2/4/5/6 at Parallel/Done).
    Also every task waiting at a cross-FMS hand-off (§10): a hand-off that
    was never recorded is fired again (never twice: the target is searched
    for a task already raised from this one), a return / finish whose
    post-commit step was lost is applied.  Returns ["#id message", ...]."""
    defn = fms_def(fms_key)
    if not defn:
        raise FmsError(f"No FMS definition “{fms_key}”.")
    ids = [int(task_id)] if task_id else []
    if not ids:
        joins = [c for c, s in defn["steps"].items()
                 if s["type"] == "join" or fms_link_waits(s)]
        waiting = sorted({WAITING_STATUS, defn.get("wait_status") or WAITING_STATUS}
                         | set(defn.get("waiting_statuses") or ()))
        cs, ss = _col(defn, "tasks", "current_stage"), _col(defn, "tasks", "status")
        tid = _col(defn, "tasks", "task_id") or "task_id"
        vis = _col(defn, "tasks", "is_view")
        if not joins or not cs or not ss:
            return []
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute(f"""SELECT `{tid}` AS i FROM {_qt(defn, 'tasks')}
                                 WHERE `{cs}` IN ({','.join(['%s'] * len(joins))})
                                   AND `{ss}` IN ({','.join(['%s'] * len(waiting))})
                                   {f'AND `{vis}` = 1' if vis else ''}""", (*joins, *waiting))
                ids = [int(r["i"]) for r in cur.fetchall()]
        finally:
            conn.close()
    notes = []
    for pid in ids:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                res = _await_release(cur, defn["fms_key"], pid, datetime.now().replace(microsecond=0))
            conn.commit()
        except FmsError as exc:
            # one task's broken hand-off / return must not stop the others
            conn.rollback()
            log.warning("fms_await_recheck %s #%s: %s", fms_key, pid, exc)
            notes.append(f"#{pid} failed: {exc}")
            continue
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if res:
            notes.append(f"#{pid} {res[1]}")
            if res[2]:
                notes += _run_post_commit(res[0], res[2], "SYSTEM")
    return notes


def fms_join_recheck(fms_key, task_id=None):
    """Re-check split parents waiting at a join (one task, or every task of
    the FMS at a join step in status Waiting) and move on those whose split
    children are all finished: for parents whose children finished before
    the engine ran (e.g. Sangam BAS months migrated into fms_ba_sangam at
    'Parallel' with P9 / P10 already Completed).  The engine itself
    re-checks only when a child finishes or is cancelled.  A parent with no
    split children is left alone.  Returns ["#id message", ...]."""
    defn = fms_def(fms_key)
    if not defn:
        raise FmsError(f"No FMS definition “{fms_key}”.")
    ids = [int(task_id)] if task_id else []
    if not ids:
        joins = [c for c, s in defn["steps"].items() if s["type"] == "join"]
        cs, ss = _col(defn, "tasks", "current_stage"), _col(defn, "tasks", "status")
        tid = _col(defn, "tasks", "task_id") or "task_id"
        vis = _col(defn, "tasks", "is_view")
        if not joins or not cs or not ss:
            return []
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute(f"""SELECT `{tid}` AS i FROM {_q(defn['task_db'], 'tasks')}
                                 WHERE `{cs}` IN ({','.join(['%s'] * len(joins))}) AND `{ss}` = %s
                                   {f'AND `{vis}` = 1' if vis else ''} ORDER BY `{tid}`""",
                            (*joins, WAITING_STATUS))
                ids = [int(r["i"]) for r in cur.fetchall()]
        finally:
            conn.close()
    notes = []
    for pid in ids:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                ver = _task_version(cur, defn, pid)
                pdefn = defn if ver in (None, defn["version"]) else (fms_def(fms_key, ver) or defn)
                kids = _children(cur, pdefn, pid)
                res = _join_release(cur, pdefn, pid, datetime.now().replace(microsecond=0)) \
                    if kids else None
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if res:
            notes.append(f"#{pid} {res[0]}")
            if res[1]:
                notes += _run_post_commit(pdefn, res[1], "SYSTEM")
    return notes


def _run_post_commit(defn, post, emp_code, depth=0):
    """Link hand-offs (each in its own transaction), join and await checks."""
    notes = []
    queue = list(post)
    while queue:
        kind, code, task_id = queue.pop(0)
        try:
            if kind == "link":
                notes.append(_do_link(defn, code, task_id, emp_code))
            elif kind == "join_check":
                conn = _conn(REG)
                try:
                    with conn.cursor() as cur:
                        res = _join_check(cur, defn, task_id, datetime.now())
                    conn.commit()
                finally:
                    conn.close()
                if res:
                    notes.append(f"parent {res[0]}")
                    queue.extend(res[1])
            elif kind == "await_check":
                res = _await_check(defn, task_id, datetime.now().replace(microsecond=0))
                if res:
                    notes.append(f"{res[0]['fms_key']} parent {res[1]}")
                    if res[2] and depth < 5:
                        notes += _run_post_commit(res[0], res[2], "SYSTEM", depth + 1)
        except Exception as exc:
            log.exception("fms post-commit %s %s failed", kind, code)
            notes.append(f"{kind} {code or ''} failed: {exc}")
    return notes


# ── link hand-offs ────────────────────────────────────────────────────────
#
# fms_step.link_mapping of a link step (JSON object):
#   "<target field>": "<source key>"  value copied from the source task (its
#                                     form values, task_name, project, task_id,
#                                     remark, fms_key)
#   "<target field>": "=TEXT"         the literal TEXT ("=P9", "=ALL"; "=" = empty)
#   "task_name" / "project"           name / project of the new task; a mapped
#                                     project (even empty) overrides the source's
#   "parent_task_id": "task_id"       the target's parent_task_id column (parallel
#                                     schemas)
#   "__gather": {"by": "task_name", "members": [...], "min": N, "status": [...],
#                "steps": [...]}
#                                     fire only when the visible tasks of this FMS
#                                     with the same task_name qualify (fms_gather_ready);
#                                     "steps" (opt-in) counts only tasks whose
#                                     current_stage is one of those steps
#   "__once": "task_name" | "task"     at most one hand-off per task_name / per task
#                                     (default "task_name" with __gather)
#   "__await": true                   a later join holds this task until the raised
#                                     task is finished (cross-FMS await)
#   "__raiser": "submitter" (default) | "raiser" | "SYSTEM" | "=CODE"
#                                     | "@<key>" a code the source holds (a form
#                                     answer; "@__doer" = the source's doer
#                                     after its move), else the submitter
#   "__carry": ["remark", "attachment"] copy the source's latest remark / attachment

LINK_SPECIAL_KEYS = ("__gather", "__once", "__await", "__raiser", "__carry",
                     # cross-FMS hand-off / return (§10)
                     "__kind", "__entry", "__wait", "__on_finish", "__on_cancel", "__reuse",
                     "__note", "__return_to", "__then", "__from_step",
                     # source columns for rows written before the engine (HR Recruitment)
                     "__task_columns",
                     # old single-row tasks at a return node (stage_scope)
                     "__legacy")
GATHER_KEYS = ("by", "members", "min", "status", "steps")


def fms_link_values(mapping, src, submitter=None):
    """Pure: what a link raises.  `src` = the source task's values plus
    task_name, project, task_id, remark, fms_key, created_by.  Returns
    {"task_name", "project", "values", "raiser", "carry"}."""
    mapping = mapping if isinstance(mapping, dict) else {}
    out = {}
    for k, v in mapping.items():
        if str(k).startswith("__"):
            continue
        if isinstance(v, str):
            out[k] = v[1:] if v.startswith("=") else src.get(v)
        else:
            out[k] = v                                   # a JSON number / bool: literal
    name = out.pop("task_name", None) or src.get("task_name")
    if "project" in mapping:
        project = out.pop("project", None)
        project = str(project).strip() if project not in (None, "") else None
    else:
        project = src.get("project")
    if src.get("__slot") and "__slot" not in out:
        out["__slot"] = src["__slot"]
    r = mapping.get("__raiser")
    rs = str(r or "").strip()
    if not rs or rs.lower() == "submitter":
        raiser = submitter or "SYSTEM"
    elif rs.lower() == "raiser":
        raiser = src.get("created_by") or submitter or "SYSTEM"
    elif rs.startswith("@"):
        # Opt-in: a code the source holds - a form answer, or "__doer" (the
        # source task's doer once it has moved on; HR Exit: the leaver's HOD
        # raises the replacement requisition). Nobody there: the submitter.
        raiser = (_codes(src.get(rs[1:].strip())) or [None])[0] or submitter or "SYSTEM"
    else:
        raiser = rs[1:] if rs.startswith("=") else rs
    raiser = str(raiser or "SYSTEM").strip().upper()[:20] or "SYSTEM"
    carry = [str(x).lower() for x in (mapping.get("__carry") or []) if str(x).lower() in ("remark", "attachment")]
    return {"task_name": name, "project": project, "values": out, "raiser": raiser, "carry": carry}


def fms_link_src_columns(defn, mapping, src, raw):
    """Pure: link_mapping "__task_columns": true (opt-in) - a source key the
    mapping names that has no stored answer is read from the tasks column
    its form field fills (fms_field_task_column; raiser_fields included),
    i.e. tasks raised before the engine hand over what their row holds.
    Without the key `src` is returned unchanged."""
    mapping = mapping if isinstance(mapping, dict) else {}
    if not mapping.get("__task_columns"):
        return src
    out, raw = dict(src or {}), raw or {}
    for k, v in mapping.items():
        if str(k).startswith("__") or not isinstance(v, str) or v.startswith("="):
            continue
        if out.get(v) not in (None, ""):
            continue
        col = fms_field_task_column(defn, v)
        if col and raw.get(col) not in (None, ""):
            got = raw[col]
            out[v] = got.isoformat() if isinstance(got, (date, datetime)) else got
    return out


def fms_link_once(mapping):
    """None | "task" | "task_name": the once-only scope of a link."""
    mapping = mapping if isinstance(mapping, dict) else {}
    o = mapping.get("__once")
    if o in (None, "", False):
        return "task_name" if mapping.get("__gather") is not None else None
    o = str(o).strip().lower()
    return "task" if o in ("task", "task_id", "parent_task_id", "true", "1") else "task_name"


def fms_gather_ready(spec, siblings):
    """Pure: may a gathered link fire?  `siblings` = the visible tasks of the
    source FMS with the same task_name ([{"task_id", "project", "status"}],
    the current one included, rows of the old code too — their stream letter
    is in project; "current_stage" when known).  spec (link_mapping "__gather"):
      steps    (opt-in) only siblings whose current_stage is one of these
               count at all: one schema can hold several kinds of task with
               the same project letter (Budget Actual: the stream child "B"
               and the P3B track task "B"; the tracks end at 'WAIT')
      status   statuses that count as done (default ["Completed"])
      members  project values (stream letters) that must ALL have a done task
      min      at least N distinct done tasks
    Neither members nor min: every sibling must be done."""
    spec = spec if isinstance(spec, dict) else {}
    want = {str(s).strip().lower() for s in (spec.get("status") or ["Completed"])}
    sibs = list(siblings or [])
    steps = spec.get("steps")
    if isinstance(steps, list) and steps:
        keep = {str(c).strip() for c in steps if str(c).strip()}
        sibs = [s for s in sibs if str(s.get("current_stage") or "").strip() in keep]
    done = [s for s in sibs if str(s.get("status") or "").strip().lower() in want]
    members = [str(m).strip().upper() for m in (spec.get("members") or []) if str(m).strip()]
    mn = spec.get("min")
    if members:
        have = {str(s.get("project") or "").strip().upper() for s in done}
        if not set(members) <= have:
            return False
    if mn not in (None, ""):
        try:
            if len({s.get("task_id") for s in done}) < int(mn):
                return False
        except (TypeError, ValueError):
            return False
    if not members and mn in (None, ""):
        return bool(sibs) and len(done) == len(sibs)
    return True


def fms_link_mapping_errors(mapping):
    """Pure: what is wrong with a link_mapping (designer)."""
    if mapping in (None, "", {}):
        return []
    if not isinstance(mapping, dict):
        return ["the link mapping must be a JSON object"]
    errs = []
    for k, v in mapping.items():
        k = str(k)
        if k.startswith("__"):
            if k not in LINK_SPECIAL_KEYS:
                errs.append(f"unknown link setting “{k}”")
            continue
        if not isinstance(v, (str, int, float, bool)) and v is not None:
            errs.append(f"“{k}” must map to a source key or a \"=literal\"")
    g = mapping.get("__gather")
    if g is not None:
        if not isinstance(g, dict):
            errs.append("“__gather” must be an object")
        else:
            for k in g:
                if k not in GATHER_KEYS:
                    errs.append(f"“__gather” has an unknown key “{k}”")
            if str(g.get("by") or "task_name") != "task_name":
                errs.append("“__gather” can only gather by task_name")
            if g.get("members") is not None and not isinstance(g.get("members"), list):
                errs.append("“__gather.members” must be a list")
            if g.get("min") not in (None, ""):
                try:
                    if int(g["min"]) < 1:
                        raise ValueError
                except (TypeError, ValueError):
                    errs.append("“__gather.min” must be a whole number ≥ 1")
            if g.get("status") is not None and not isinstance(g.get("status"), list):
                errs.append("“__gather.status” must be a list")
            if g.get("steps") is not None and not isinstance(g.get("steps"), list):
                errs.append("“__gather.steps” must be a list of step codes")
    o = mapping.get("__once")
    if o not in (None, "", False, True) and str(o).strip().lower() not in (
            "task", "task_id", "parent_task_id", "task_name"):
        errs.append("“__once” must be \"task_name\" or \"task\"")
    c = mapping.get("__carry")
    if c is not None and (not isinstance(c, list) or any(str(x).lower() not in ("remark", "attachment") for x in c)):
        errs.append("“__carry” lists remark and/or attachment")
    k = mapping.get("__kind")
    if k not in (None, "") and str(k).strip().lower() not in XFMS_KINDS:
        errs.append("“__kind” must be handoff, return or return_in")
    e = mapping.get("__entry")
    if e not in (None, "", []):
        if not isinstance(e, (str, list)):
            errs.append("the entry step must be a step code or a list of {when, step}")
        else:
            for r in ([e] if isinstance(e, str) else e):
                if isinstance(r, str):
                    if not r.strip():
                        errs.append("an entry step is empty")
                    continue
                if not isinstance(r, dict) or not str(r.get("step") or "").strip():
                    errs.append("every entry rule needs the step it enters")
                    continue
                if r.get("when") not in (None, "", {}):
                    for m in fms_condition_errors(fms_parse_condition(r.get("when"))):
                        errs.append(f"entry {r.get('step')}: {m}")
    for key in ("__on_finish", "__on_cancel"):
        v = mapping.get(key)
        if v not in (None, "") and str(v).strip().lower() not in XFMS_END:
            errs.append(f"“{key}” must be continue, end or cancel")
    v = mapping.get("__then")
    if v not in (None, "") and str(v).strip().lower() not in RETURN_THEN:
        errs.append("“__then” must be complete, returned or continue")
    for key in ("__return_to", "__from_step"):
        v = mapping.get(key)
        if v not in (None, "") and not re.match(r"^[A-Za-z0-9_]{1,20}$", str(v)):
            errs.append(f"“{key}” must be a step code")
    if mapping.get("__note") is not None and not isinstance(mapping.get("__note"), str):
        errs.append("“__note” must be text")
    lg = mapping.get("__legacy")
    if lg not in (None, "", []):
        rows = lg if isinstance(lg, list) else [lg]
        for r in rows:
            if not isinstance(r, dict) or not str(r.get("fms") or "").strip() \
                    or not str(r.get("step") or "").strip():
                errs.append("every “__legacy” row needs the FMS (fms) and its step (step)")
                continue
            if r.get("when") not in (None, "", {}):
                for m in fms_condition_errors(fms_parse_condition(r.get("when"))):
                    errs.append(f"__legacy {r.get('step')}: {m}")
    return errs


def _siblings(cur, defn, task_name):
    """Visible tasks of this FMS with that task_name (gather input)."""
    tid = _col(defn, "tasks", "task_id") or "task_id"
    nm = _col(defn, "tasks", "task_name") or "task_name"
    pc, sc = _col(defn, "tasks", "project"), _col(defn, "tasks", "status")
    cs = _col(defn, "tasks", "current_stage")
    vis = _col(defn, "tasks", "is_view")
    cur.execute(f"""SELECT `{tid}` AS task_id, {f'`{pc}`' if pc else 'NULL'} AS project,
                           {f'`{sc}`' if sc else 'NULL'} AS status,
                           {f'`{cs}`' if cs else 'NULL'} AS current_stage
                      FROM {_qt(defn, 'tasks')}
                     WHERE `{nm}` = %s{f' AND `{vis}` = 1' if vis else ''}""", (task_name,))
    return cur.fetchall()


def _do_link(defn, link_code, task_id, emp_code):
    """Raise the link step's task in its target FMS (own transaction), with
    the gather / once-only / await settings of its link_mapping.  Once-only
    hand-offs are serialised by a named MySQL lock and recorded as the
    source task's __linked value (a failed raise leaves no mark, so the next
    qualifying submit raises it)."""
    st = defn["steps"].get(link_code) or {}
    kind = fms_xfms_kind(st)
    if kind == "return":
        return _do_return(defn, link_code, task_id, emp_code)
    if kind == "return_in":
        return f"link {link_code}: a “return from” node raises nothing"
    target = st.get("link_fms_key")
    if not target:
        return f"link {link_code} has no target"
    mapping = st.get("link_mapping") or {}
    gather = mapping.get("__gather")
    waits = fms_link_waits(st)
    # A waiting hand-off is once per waiting episode (its own lock below).
    once = None if waits else fms_link_once(mapping)
    conn = _conn(REG)
    lock = None
    reopen = None
    try:
        with conn.cursor() as cur:
            task = _fetch_task(cur, defn, task_id, visible_only=False)
            if not task:
                return f"link {link_code}: task #{task_id} not found"
            if waits:
                lock = "fmsho:" + __import__("hashlib").md5(
                    f"{defn['task_db']}|{link_code}|#{task_id}".encode()).hexdigest()
                conn.commit()
                cur.execute("SELECT GET_LOCK(%s, 15) AS g", (lock,))
                if not (cur.fetchone() or {}).get("g"):
                    lock = None
                    return f"link {link_code}: another hand-off is running, not raised"
                conn.commit()                 # fresh snapshot after the lock
                task = _fetch_task(cur, defn, task_id, visible_only=False)
                if not _xfms_waiting_at(defn, task, link_code):
                    return f"link {link_code}: task #{task_id} no longer waits here"
                ep = _xfms_episode(cur, defn, task_id, link_code)
                if ep["handed"]:
                    return f"link {link_code}: already handed over ({ep['linked_value']})"
                # a raise that committed while its __linked mark was lost
                tdef0 = fms_def(target)
                found = _xfms_find_child(cur, tdef0, f"{defn['fms_key']}#{task_id}",
                                         ep["waiting_id"]) if tdef0 else None
                if found:
                    _store_values(cur, defn, task_id, link_code, {"__linked": f"{target}#{found}"},
                                  None, emp_code)
                    conn.commit()
                    return f"link {link_code}: found {target} #{found} (already raised)"
                if mapping.get("__reuse") and ep.get("prev_value"):
                    reopen = ep["prev_value"]
            if once:
                scope = f"#{task_id}" if once == "task" else str(task["task_name"] or "")
                lock = "fmsln:" + __import__("hashlib").md5(
                    f"{defn['task_db']}|{link_code}|{scope}".encode()).hexdigest()
                conn.commit()
                cur.execute("SELECT GET_LOCK(%s, 15) AS g", (lock,))
                if not (cur.fetchone() or {}).get("g"):
                    lock = None
                    return f"link {link_code}: another hand-off is running, not raised"
                conn.commit()                 # fresh snapshot after the lock
                ids = [task_id] if once == "task" else \
                    [r["task_id"] for r in _siblings(cur, defn, task["task_name"])] or [task_id]
                ph = ",".join(["%s"] * len(ids))
                cur.execute(f"""SELECT value FROM alcovedb_2024.fms_task_value
                                 WHERE task_db = %s AND step_code = %s AND field_key = '__linked'
                                   AND is_view = 1 AND task_id IN ({ph}) LIMIT 1""",
                            (defn["task_db"], link_code, *ids))
                done = cur.fetchone()
                if done:
                    return f"link {link_code}: already raised ({done['value']})"
            if gather is not None:
                if not fms_gather_ready(gather, _siblings(cur, defn, task["task_name"])):
                    return f"link {link_code}: waiting for the other tasks of {task['task_name']}"
            vals = _task_values(cur, defn, task_id)
            # A row written before the engine has no fms_task_value answers:
            # the tasks columns its form fields fill stand in (missing keys
            # only), so a hand-off of an old BOQ row carries its budget head.
            for k, v in _route_values(defn, task.get("raw"), {}).items():
                vals.setdefault(k, v)
            raw = task.get("raw") or {}
            for k, spec in ((defn.get("tracker_config") or {}).get("derived") or {}).items():
                col = str((spec or {}).get("task_column") or "") if isinstance(spec, dict) else ""
                if col and raw.get(col) not in (None, ""):
                    vals.setdefault(k, raw[col])
            last = {}
            mp = fms_link_values(mapping, {})
            if mp["carry"] and (defn.get("cols") or {}).get("task_updates"):
                tu_id, _f = _tu_key(defn)
                order = _col(defn, "task_updates", "update_id") or _col(defn, "task_updates", "actual_time")
                cur.execute(f"""SELECT * FROM {_qt(defn, 'task_updates')} WHERE `{tu_id}` = %s
                                 {f'ORDER BY `{order}` DESC' if order else ''} LIMIT 1""", (task_id,))
                last = cur.fetchone() or {}
            src = {**vals, "task_name": task["task_name"], "project": task["project"],
                   "task_id": task_id, "remark": task.get("remark"), "fms_key": defn["fms_key"],
                   "created_by": task.get("created_by"),
                   # the doer the source task has now ("__raiser": "@__doer")
                   "__doer": task.get("actual_doer")}
            src = fms_link_src_columns(defn, mapping, src, task.get("raw"))
            lv = fms_link_values(mapping, src, emp_code)
            out = dict(lv["values"])
            out["__source"] = f"{defn['fms_key']}#{task_id}"
            remark, files = "", None
            if "remark" in lv["carry"]:
                remark = _get(defn, "task_updates", last, "remark") or ""
            if "attachment" in lv["carry"]:
                a = _get(defn, "task_updates", last, "attachment_path")
                if not fms_paths(a) and last:
                    # The hand-off step was submitted without a new file (e.g.
                    # BOQ P6 after the BOQ was attached at BP5): carry the
                    # task's latest uploaded file, so it still shows on the
                    # receiving FMS (Estimation P14, flowchart v5).
                    acol = _col(defn, "task_updates", "attachment_path")
                    if acol:
                        cur.execute(f"""SELECT `{acol}` AS a FROM {_qt(defn, 'task_updates')}
                                         WHERE `{tu_id}` = %s AND `{acol}` IS NOT NULL
                                           AND TRIM(`{acol}`) NOT IN ('', '-', '--')
                                         {f'ORDER BY `{order}` DESC' if order else ''} LIMIT 1""",
                                    (task_id,))
                        a = (cur.fetchone() or {}).get("a")
                files = {"attachment": a} if fms_paths(a) else None
            # __entry: the target step, chosen on the SOURCE task's values.
            entry = fms_entry_step(mapping, _route_ctx(defn, task, vals)) \
                if mapping.get("__entry") not in (None, "", []) else None
            tid = None
            if reopen:
                tid = _xfms_reopen(reopen, entry, out, files, remark, lv["raiser"])
            if not tid:
                tid = fms_raise(target, lv["task_name"], lv["project"], out, files, lv["raiser"],
                                source="link", remark=remark, allow_draft=False, entry_step=entry)
            _store_values(cur, defn, task_id, link_code, {"__linked": f"{target}#{tid}"},
                          None, emp_code)
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if lock:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT RELEASE_LOCK(%s)", (lock,))
            except Exception:
                pass
        conn.close()
    return f"handed off to {target} #{tid}"


# ── cross-FMS hand-off: wait, return, finish (§10) ────────────────────────
#
# Marks in fms_task_value (ids are global, so "newer than" = larger id):
#   source  __waiting = <link code>   written when it starts waiting there
#           __linked  = "<key>#<id>"  written when the hand-off is done; a
#                                     __linked newer than the last __waiting
#                                     = this episode is handed over
#           __returned_from = "<key>#<id>"  written when a return moved it
#   target  __source  = "<key>#<id>"  the task that handed it over
#           __return  = <return node> written (with the move) when it reaches
#                                     a return node; newer than the source's
#                                     __linked = "send it back"

def _xfms_waiting_at(defn, task, code):
    if not task:
        return False
    waiting = {WAITING_STATUS, defn.get("wait_status") or WAITING_STATUS} \
        | set(defn.get("waiting_statuses") or ())
    return str(task.get("current_stage") or "").strip() == code and task.get("status") in waiting


def _xfms_marks(cur, task_db, task_id, keys, step_code=None):
    ph = ",".join(["%s"] * len(keys))
    args = [task_db, task_id, *keys] + ([step_code] if step_code else [])
    cur.execute(f"""SELECT id, step_code, field_key, value FROM alcovedb_2024.fms_task_value
                     WHERE task_db = %s AND task_id = %s AND field_key IN ({ph}) AND is_view = 1
                     {'AND step_code = %s' if step_code else ''} ORDER BY id""", tuple(args))
    return cur.fetchall()


def fms_xfms_episode(rows):
    """Pure: the current waiting episode of a source task at one hand-off
    step from its __waiting / __linked rows ({"id", "field_key", "value"}):
    {"waiting_id", "handed", "linked_id", "linked_value", "prev_value"}
    (prev_value = the target task of the episode before, for __reuse)."""
    rows = sorted(rows or [], key=lambda r: int(r["id"]))
    w = [r for r in rows if r["field_key"] == "__waiting"]
    wid = int(w[-1]["id"]) if w else 0
    linked = [r for r in rows if r["field_key"] == "__linked"]
    cur_l = [r for r in linked if int(r["id"]) > wid]
    prev = [r for r in linked if int(r["id"]) < wid]
    return {"waiting_id": wid, "handed": bool(cur_l),
            "linked_id": int(cur_l[-1]["id"]) if cur_l else None,
            "linked_value": cur_l[-1]["value"] if cur_l else None,
            "prev_value": prev[-1]["value"] if prev else None}


def _xfms_episode(cur, defn, task_id, code):
    return fms_xfms_episode(_xfms_marks(cur, defn["task_db"], task_id, ("__waiting", "__linked"), code))


def _xfms_find_child(cur, tdefn, src_ref, after_id):
    """A task of tdefn raised (or re-opened) from src_ref after mark id
    `after_id` (a hand-off whose __linked mark was lost), or None."""
    cur.execute("""SELECT task_id FROM alcovedb_2024.fms_task_value
                    WHERE task_db = %s AND field_key = '__source' AND value = %s AND id > %s
                      AND is_view = 1 ORDER BY id DESC LIMIT 1""",
                (tdefn["task_db"], src_ref, int(after_id or 0)))
    r = cur.fetchone()
    return int(r["task_id"]) if r else None


def _last_update(cur, defn, task_id):
    if not (defn.get("cols") or {}).get("task_updates"):
        return {}
    tu_id, _f = _tu_key(defn)
    order = _col(defn, "task_updates", "update_id") or _col(defn, "task_updates", "actual_time")
    cur.execute(f"""SELECT * FROM {_qt(defn, 'task_updates')} WHERE `{tu_id}` = %s
                     {f'ORDER BY `{order}` DESC' if order else ''} LIMIT 1""", (task_id,))
    return cur.fetchone() or {}


def _task_defn_at(cur, key, task_id):
    base = fms_def(key)
    if not base:
        return None
    ver = _task_version(cur, base, task_id)
    return base if ver in (None, base["version"]) else (fms_def(key, ver) or base)


def _xfms_reopen(ref, entry, values, files, remark, raiser):
    """__reuse: send the target task `ref` ("<key>#<id>") that a return node
    ended back into `entry` (None = its first step).  Returns its id, or None
    when it cannot be re-opened (then a new task is raised)."""
    m = _SOURCE_RE.match(str(ref or ""))
    if not m:
        return None
    key, cid = m.group(1), int(m.group(2))
    now = datetime.now().replace(microsecond=0)
    post = []
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            tdefn = _task_defn_at(cur, key, cid)
            if not tdefn or tdefn["status"] != "published":
                return None
            child = _fetch_task(cur, tdefn, cid, lock=True)
            if not child or child["status"] not in ("Completed", RETURNED_STATUS):
                return None
            at = str(child["current_stage"] or "").strip()
            if fms_xfms_kind(tdefn["steps"].get(at)) != "return":
                return None
            allv = {**_task_values(cur, tdefn, cid), **(values or {})}
            ctx = _route_ctx(tdefn, child, allv)
            if entry:
                if entry not in tdefn["steps"]:
                    raise FmsError(f"{tdefn['title']} has no step {entry} to hand the task over to.")
                plan = _walk(tdefn, entry, False, ctx=ctx, via=(at, ""))
            else:
                plan = fms_first_step(tdefn, ctx)
            if plan["kind"] != "move":
                return None
            plan.update(decision="Re-sent")
            _store_values(cur, tdefn, cid, at, values, files, raiser)
            _apply_plan(cur, tdefn, child, plan, now, allv, raiser, remark,
                        (files or {}).get("attachment"), child.get("created_at") or now, post)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if post:
        _run_post_commit(tdefn, post, raiser)
    return cid


def _do_return(defn, code, child_id, emp_code):
    """Post-commit of a task that reached return node `code`: release the
    source task that handed it over (_handoff_release reads the marks, so
    this is safe to run twice)."""
    now = datetime.now().replace(microsecond=0)
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            vals = _task_values(cur, defn, child_id)
            m = _SOURCE_RE.match(str(vals.get("__source") or ""))
            if not m:
                return f"return {code}: #{child_id} was not handed over by another FMS"
            pkey, pid = m.group(1), int(m.group(2))
            res = _await_release(cur, pkey, pid, now, emp_code or "SYSTEM")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if not res:
        return f"return {code}: {pkey} #{pid} is not waiting for it"
    notes = [f"{pkey} #{pid} {res[1]}"]
    if res[2]:
        notes += _run_post_commit(res[0], res[2], emp_code or "SYSTEM")
    return "; ".join(notes)


def fms_return_in_node(pdefn, target_key, from_step=None):
    """The source FMS's "return_in" node for returns from `target_key`
    (one naming `from_step` first), or None."""
    hits = [c for c in pdefn.get("order") or []
            if fms_xfms_kind(pdefn["steps"][c]) == "return_in"
            and str(pdefn["steps"][c].get("link_fms_key") or "").strip().lower()
            == str(target_key or "").strip().lower()]
    if from_step:
        exact = [c for c in hits if str((pdefn["steps"][c].get("link_mapping") or {})
                                        .get("__from_step") or "").strip() == from_step]
        if exact:
            return exact[0]
    return hits[0] if hits else None


def _handoff_release(cur, pdefn, parent, now, emp="SYSTEM"):
    """A source task waiting at hand-off step L (row locked by the caller):
      * hand-off not recorded yet  -> fire it again (post-commit "link");
      * its target task reached a return node after the hand-off -> move the
        source into the return's step, carrying the mapped values, remark
        and attachment;
      * its target task finished / was cancelled -> __on_finish /
        __on_cancel (continue along L's arrow out | end | cancel).
    Returns (parent_defn, message, post_commit) or None (nothing to do)."""
    pid = parent["task_id"]
    code = str(parent["current_stage"] or "").strip()
    st = pdefn["steps"].get(code) or {}
    mapping = st.get("link_mapping") or {}
    if not _xfms_waiting_at(pdefn, parent, code):
        return None
    ep = _xfms_episode(cur, pdefn, pid, code)
    if not ep["handed"]:
        return pdefn, f"hand-off at {code} not recorded; handing over again", [("link", code, pid)]
    m = _SOURCE_RE.match(str(ep["linked_value"] or ""))
    if not m:
        return None
    ckey, cid = m.group(1), int(m.group(2))
    cdefn = _task_defn_at(cur, ckey, cid)
    if not cdefn:
        return None
    ctitle = _FMS_PREFIX.sub("", cdefn["title"] or "").strip() or cdefn["fms_key"]
    pvals = _task_values(cur, pdefn, pid)
    is_child = "__parent" in pvals
    created = parent.get("created_at") or now
    marks = [r for r in _xfms_marks(cur, cdefn["task_db"], cid, ("__return",))
             if int(r["id"]) > int(ep["linked_id"] or 0)]
    if marks:
        node_code = str(marks[-1]["value"] or marks[-1]["step_code"] or "").strip()
        return _xfms_return_into(cur, pdefn, parent, code, cdefn, cid, node_code, pvals,
                                 now, emp, is_child, created)
    child = _fetch_task(cur, cdefn, cid, visible_only=False)
    vis = _col(cdefn, "tasks", "is_view")
    hidden = child is None or bool(vis and str(child["raw"].get(vis)) == "0")
    if hidden or child["status"] in ("Cancelled", "Canceled"):
        how, why = fms_xfms_end(mapping, "__on_cancel"), f"{ctitle} #{cid} was cancelled."
    elif child["status"] in DONE_STATUSES:
        how, why = fms_xfms_end(mapping, "__on_finish"), f"{ctitle} #{cid} finished."
    else:
        return None
    post = []
    if how == "cancel":
        _write_update(cur, pdefn, pid, parent["task_name"], parent["project"], code, "Cancelled",
                      "Cancelled", why, None, parent["planned_end_time"], now, "SYSTEM", None, None)
        _cancel_row(cur, pdefn, parent, None, why, "SYSTEM")
        post.append(("join_check", None, pid))
        if _is_linked_child(pdefn, pvals):
            post.append(("await_check", None, pid))
        return pdefn, f"cancelled ({why})", post
    if how == "end":
        _finish_task(cur, pdefn, parent, None, now, "SYSTEM", why, None, None)
        if is_child:
            post.append(("join_check", None, pid))
        if _is_linked_child(pdefn, pvals):
            post.append(("await_check", None, pid))
        return pdefn, f"completed ({why})", post
    ctx = _route_ctx(pdefn, parent, pvals)
    plan = _walk(pdefn, _default_next(pdefn, code, ctx), is_child, seen={code}, ctx=ctx,
                 via=(code, ""))
    plan.update(decision=None)
    msg = _apply_plan(cur, pdefn, parent, plan, now, pvals, "SYSTEM", why, None, created, post)
    return pdefn, msg, post


def _xfms_return_into(cur, pdefn, parent, code, cdefn, cid, node_code, pvals, now, emp,
                      is_child, created):
    """Move the waiting source task into the step the return node names
    (or its "return from" node points at), with the return's carried data."""
    pid = parent["task_id"]
    node = cdefn["steps"].get(node_code) or {}
    lm = node.get("link_mapping") or {}
    to = str(lm.get("__return_to") or "").strip()
    child = _fetch_task(cur, cdefn, cid, visible_only=False) or {}
    last = _last_update(cur, cdefn, cid)
    ctx0 = _route_ctx(pdefn, parent, pvals)
    if to:
        if to not in pdefn["steps"]:
            raise FmsError(f"{pdefn['title']} has no step {to} to take the return of "
                           f"{cdefn['title']} #{cid} into.")
        target, via = to, (code, "Returned")
    else:
        came_from = str(_get(cdefn, "task_updates", last, "from_stage", "") or "").strip() or None
        rin = fms_return_in_node(pdefn, cdefn["fms_key"], came_from)
        if not rin:
            raise FmsError(f"{pdefn['title']} has no step to take back a return from {cdefn['title']}: "
                           "set the Return node's step, or add a “Return from” node.")
        target, via = _default_next(pdefn, rin, ctx0), (rin, "")
        if not target:
            raise FmsError(f"The “Return from {cdefn['title']}” node {rin} of {pdefn['title']} has no arrow out.")
    cvals = _task_values(cur, cdefn, cid)
    remark_c = str(_get(cdefn, "task_updates", last, "remark") or "").strip()
    src = {**cvals, "task_name": child.get("task_name"), "project": child.get("project"),
           "task_id": cid, "remark": remark_c, "fms_key": cdefn["fms_key"],
           "created_by": child.get("created_by")}
    back = {k: v for k, v in lm.items() if not str(k).startswith("__")
            and k not in ("task_name", "project")}
    lv = fms_link_values({**back, "__carry": lm.get("__carry") or []}, src, emp)
    vals = {k: v for k, v in lv["values"].items() if not str(k).startswith("__")}
    remark = remark_c if "remark" in lv["carry"] else ""
    attachment = _get(cdefn, "task_updates", last, "attachment_path") \
        if "attachment" in lv["carry"] else None
    ctitle = _FMS_PREFIX.sub("", cdefn["title"] or "").strip() or cdefn["fms_key"]
    rtext = f"Returned from {ctitle} #{cid}" + (f": {remark}" if remark else ".")
    _store_values(cur, pdefn, pid, code, {**vals, "__returned_from": f"{cdefn['fms_key']}#{cid}"},
                  None, emp)
    allv = {**pvals, **vals}
    ctx = _route_ctx(pdefn, parent, allv)
    plan = _walk(pdefn, target, is_child, ctx=ctx, via=via)
    plan.update(decision="Returned")
    post = []
    msg = _apply_plan(cur, pdefn, parent, plan, now, allv, emp, rtext, attachment or None,
                      created, post)
    return pdefn, f"returned from {ctitle} #{cid}: {msg}", post


_SWEEP = {"at": 0.0}
SWEEP_EVERY = 600


def fms_handoff_sweep(claim=None, force=False):
    """Recovery for cross-FMS hand-offs (§10): every PUBLISHED FMS with a
    waiting hand-off step gets fms_await_recheck (lost hand-offs fired,
    lost returns / finishes applied).  At most every 10 minutes per process,
    claimed per 10-minute slot when `claim` is given.  Opt-in by data: no
    such step, nothing is read beyond one query."""
    if not force and _time.time() - _SWEEP["at"] < SWEEP_EVERY:
        return []
    _SWEEP["at"] = _time.time()
    if claim:
        slot = datetime.now().strftime("%Y-%m-%d %H:") + f"{datetime.now().minute // 10}0"
        if not claim("fms_handoff_sweep", slot):
            return []
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT DISTINCT d.fms_key FROM alcovedb_2024.fms_step s
                             JOIN alcovedb_2024.fms_definition d
                               ON d.fms_id = s.fms_id AND d.current_version = s.version
                            WHERE s.type = 'link' AND s.is_view = 1 AND d.is_view = 1
                              AND d.status = 'published'
                              AND s.link_mapping LIKE '%__wait%'""")
            keys = [r["fms_key"] for r in cur.fetchall()]
    finally:
        conn.close()
    notes = []
    for k in keys:
        try:
            notes += [f"{k} {n}" for n in fms_await_recheck(k)]
        except Exception as exc:
            log.exception("fms hand-off sweep %s failed", k)
            notes.append(f"{k} failed: {exc}")
    return notes


# ══════════════════════════════════════════════════════════════════════════
#  RAISE / SUBMIT / CANCEL
# ══════════════════════════════════════════════════════════════════════════

def _require_def(fms_key, allow_draft):
    defn = fms_def(fms_key)
    if not defn:
        raise FmsError(f"No FMS definition “{fms_key}”.")
    if defn["status"] == "retired" or (defn["status"] != "published" and not allow_draft):
        raise FmsError(f"{defn['title']} is {defn['status']}, not published.")
    if not defn.get("cols", {}).get("tasks"):
        raise FmsError(f"`{defn['task_db']}`.tasks is not reachable.")
    return defn


def fms_task_name_default(defn, raiser, values=None, now=None):
    """tracker_config.task_name_template, e.g. "{raiser_name}" (what several
    coded FMS stored) or "{title} {DD}-{Mon}-{YY}"; else the FMS title.
    Placeholders: raiser_name, raiser_code, title, project, DD, MM, Mon, YY,
    YYYY, any raise-form field key, and task_id - left as "{task_id}" here
    and filled with the new task's id by fms_raise once the row exists
    (e.g. "VENDOR-{task_id}")."""
    tpl = str((defn.get("tracker_config") or {}).get("task_name_template") or "").strip()
    if not tpl:
        return defn["title"]
    now = now or datetime.now()
    name = ""
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT alcovedb_2024.emp_name(%s) AS n", (raiser,))
                name = (cur.fetchone() or {}).get("n") or ""
        finally:
            conn.close()
    except Exception:
        log.exception("raiser name lookup failed")
    ctx = {k: ("" if v is None else str(v)) for k, v in (values or {}).items()}
    ctx.update(raiser_name=name or raiser, raiser_code=raiser, title=defn["title"],
               project=ctx.get("project", ""), DD=f"{now:%d}", MM=f"{now:%m}", Mon=f"{now:%b}",
               YY=f"{now:%y}", YYYY=f"{now:%Y}", task_id="{task_id}")
    # tracker_config.task_name_fallback: used when the template comes out
    # empty - e.g. "{vendor_name}" on a raise with no vendor name gives
    # "VENDOR-{task_id}" instead of the bare FMS title.
    fb = str((defn.get("tracker_config") or {}).get("task_name_fallback") or "").strip()
    try:
        name = tpl.format_map(_SafeDict(ctx)).strip()
        if not name and fb:
            name = fb.format_map(_SafeDict(ctx)).strip()
        return name or defn["title"]
    except Exception:
        return defn["title"]


TASK_ID_TOKEN = "{task_id}"


def fms_task_name_with_id(task_name, task_id):
    """Pure: "{task_id}" in a task name replaced by the new task's id."""
    return str(task_name or "").replace(TASK_ID_TOKEN, str(task_id))


def _emp_name_safe(code):
    """Person_Accountable of an employee code, or the code itself."""
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT alcovedb_2024.emp_name(%s) AS n", (code,))
                return (cur.fetchone() or {}).get("n") or code
        finally:
            conn.close()
    except Exception:
        return code


class _SafeDict(dict):
    def __missing__(self, k):
        return ""


def fms_derived_spec_value(spec, values, project, raiser):
    """Pure: one tracker_config.derived value (or None).
      {"value": "IT ESTI-"}                         a literal
      {"from": "project", "map": {...}, "default"}  the project (or a form
                                                    answer) looked up in "map"
                                                    (case / blanks ignored)
      {"from": "@raiser"}                           the raiser's code
      {"from": "<field key>"}                       a copy of that answer"""
    if not isinstance(spec, dict):
        return None
    if "value" in spec:
        return spec["value"]
    src = str(spec.get("from") or "").strip()
    if src == "@raiser":
        v = raiser
    elif src == "project":
        v = project if project not in (None, "") else _ctx_value(values or {}, "project")
    else:
        v = _ctx_value(values or {}, src) if src else None
    mp = spec.get("map")
    if isinstance(mp, dict):
        want = re.sub(r"\s+", " ", str(v or "")).strip().upper()
        hit = next((mv for mk, mv in mp.items()
                    if re.sub(r"\s+", " ", str(mk)).strip().upper() == want), None)
        v = hit if hit is not None else spec.get("default")
    elif v in (None, "") and "default" in spec:
        v = spec.get("default")
    return v


def fms_derived_values(defn, values, project, raiser):
    """tracker_config.derived (opt-in): values the raise computes instead of
    asking - {key: spec} (fms_derived_spec_value).  A key the caller already
    supplied (a hand-off's mapped value) is kept.  Each value is added to
    `values` (stored in fms_task_value, usable in task_name_template); a spec
    with "task_column" also fills that tasks column.  Returns {column: value}
    (never an engine-owned column)."""
    specs = (defn.get("tracker_config") or {}).get("derived") or {}
    if not isinstance(specs, dict) or not specs:
        return {}
    owned = set()
    for name in _ENGINE_OWNED:
        owned |= set(_cols_for(defn, "tasks", name))
    cols = {}
    for key, spec in specs.items():
        if not isinstance(spec, dict):
            continue
        if str(values.get(key) or "").strip():
            v = values[key]
        else:
            v = fms_derived_spec_value(spec, values, project, raiser)
            if v in (None, ""):
                continue
            values[key] = v
        col = str(spec.get("task_column") or "").strip()
        if col and _IDENT.match(col) and col not in owned:
            cols[col] = v
    return cols


def fms_event_time(at=None, now=None):
    """Pure: the time a raise / submit is recorded at - `at` (opt-in: a
    machine feed's own timestamp, e.g. Salesforce's completed_at for a step
    pushed a day later) when it is a datetime not in the future, else now;
    microseconds dropped.  Without `at` this is datetime.now() as before."""
    now = (now or datetime.now()).replace(microsecond=0)
    if isinstance(at, datetime):
        at = at.replace(microsecond=0)
        return at if at <= now else now
    return now


def fms_raise(fms_key, task_name, project, values, files, raiser_code, source="manual",
              remark="", allow_draft=False, slot=None, entry_step=None, at=None):
    """Raise a task: tasks row at the first work step after start, a
    task_updates row (start -> first step), fms_task_version, and the form
    answers in fms_task_value.  `files` = {field_key: stored path}; key
    'attachment' goes to attachment_path.  Returns the new task_id.

    The project column gets an fms_project name, or one of the FMS's own
    tracker_config.project_values (stream letters); a raise field of type
    'project' or mapped onto the project column supplies it when `project`
    is empty.  `slot` (a schedule's slot date, or values["__slot"] carried by
    a link) is stored as __slot: the period of the calendar_days / month_day
    / floor deadline rules.  values["__source"] (a link's "<fms_key>#<id>")
    is kept; otherwise __source records `source`.  values["parent_task_id"]
    fills the parent_task_id column where the schema has one.
    `entry_step` (a cross-FMS hand-off's __entry): the task starts at that
    step instead of the first step after start (walked from there: a work
    step is entered as is; deadline / doer are that step's).
    `at` (opt-in, machine feeds): when the raise happened at the source
    (Salesforce's completed_at); created_at and the first deadline count
    from it, never from a future time (fms_event_time)."""
    defn = _require_def(fms_key, allow_draft)
    values, files = dict(values or {}), dict(files or {})
    raiser = str(raiser_code or "SYSTEM").strip().upper()[:20]
    human = source in ("manual", "form", "public")
    prows = fms_project_rows()
    pvals = defn.get("project_values") or []
    raise_fields = _resolve_field_options(defn, defn["forms"].get(int(defn["raise_form_id"] or 0), []))
    fixed = fms_fixed_project(defn)
    if fixed:
        # tracker_config.fixed_project: every task of this FMS gets that
        # project; the project field is not asked.
        raise_fields = [f for f in raise_fields if f.get("type") != "project"]
        project = fixed
    proj_cols = set(_cols_for(defn, "tasks", "project"))
    errs = fms_validate_values(raise_fields, values, files,
                               projects=list(prows) + list(pvals)) if human else []
    if not human:
        # Machine feeds skip required checks but a project answer must still
        # be a listed project (legacy aliases mapped to the listed name).
        for f in raise_fields:
            if f.get("type") == "project" and str(values.get(f["field_key"]) or "").strip():
                canon = fms_task_project(values[f["field_key"]], prows, pvals, allow_alias=True)
                if not canon:
                    errs.append(f"“{values[f['field_key']]}” is not a listed project.")
                else:
                    values[f["field_key"]] = canon
                    # tracker_config.machine_form_projects_only (opt-in): a machine
                    # raise must also be one of the form's own projects - e.g. Sales
                    # Collection runs for THE CURVE / ALCOVE DUETS only, no Sangam tasks.
                    fopts = [str(o).strip().upper() for o in (f.get("options") or []) if str(o).strip()]
                    if ((defn.get("tracker_config") or {}).get("machine_form_projects_only")
                            and fopts and canon.strip().upper() not in fopts):
                        errs.append(f"“{canon}” is not one of this FMS's projects.")
    tc = defn.get("tracker_config") or {}
    if human and tc.get("raise_attachment_required") and not files.get("attachment"):
        errs.append("Attachment is required.")
    # tracker_config.raise_remark_required (opt-in): the raise page's Remark
    # must be filled (FMS Budget New / Modification & Release: the request's reason).
    if human and tc.get("raise_remark_required") and not str(remark or "").strip():
        errs.append("Remark is required.")
    if errs:
        raise FmsError(" ".join(errs))
    # The task's project column only ever gets a name from fms_project (or
    # this FMS's own project_values).
    if not str(project or "").strip():
        project = next((values.get(f["field_key"]) for f in raise_fields
                        if (f.get("type") == "project"
                            or (f.get("task_column") and f["task_column"] in proj_cols))
                        and values.get(f["field_key"])), "")
    if str(project or "").strip():
        canon = fms_task_project(project, prows, pvals, allow_alias=not human)
        keep_as = str(tc.get("unlisted_project_to") or "").strip()
        if not canon and not human and keep_as:
            # tracker_config.unlisted_project_to (opt-in): a machine raise (a
            # hand-off from an FMS whose old rows carry free-text projects,
            # e.g. HR Recruitment's 'HO') is not refused; the task gets no
            # project and the text is kept as that value.
            values[keep_as] = str(project).strip()
            canon = None
        elif not canon:
            raise FmsError(f"“{project}” is not a listed project.")
        project = canon
    else:
        project = None
    if human:
        _check_raise_rules(defn, raiser, project, values)
        _apply_raise_prefill(defn, raise_fields, project, values)
        _check_raise_doers(defn, project, values)
    derived_cols = fms_derived_values(defn, values, project, raiser)
    slot_d = _as_date(slot) or _as_date(values.get("__slot"))
    if slot_d:
        values["__slot"] = slot_d.isoformat()
    parent_ref = values.get("parent_task_id")
    parent_ref = int(parent_ref) if str(parent_ref or "").strip().isdigit() else None
    starts = [c for c in defn["order"] if defn["steps"][c]["type"] == "start"]
    start_code = starts[0] if starts else "P0"
    rctx = _route_ctx(defn, {"project": project}, values, raiser=raiser, from_stage="")
    entry_step = str(entry_step or "").strip() or None
    if entry_step:
        if entry_step not in defn["steps"]:
            raise FmsError(f"{defn['title']} has no step {entry_step} to hand the task over to.")
        plan = _walk(defn, entry_step, False, ctx=rctx, via=(start_code, ""))
    else:
        plan = fms_first_step(defn, rctx)
    if plan["kind"] not in ("move", "split"):
        raise FmsError("The flow has no step to act on after Start.")
    now = fms_event_time(at)
    if (defn.get("tracker_config") or {}).get("task_name_from_template") \
            and (defn.get("tracker_config") or {}).get("task_name_template"):
        # The FMS names its own tasks (Estimation: "{boq_ref}{task_id}" ->
        # ESTI-<its own id>), even when a hand-off passes the source task's
        # name - which made Estimation #380 read "ESTI-332" (05-Nov-2026).
        task_name = ""
    task_name = (task_name or fms_task_name_default(defn, raiser, values, now)).strip()
    if "{task_id}" in task_name:
        # display_source_id: a handed-over task carries its source's number
        # in its name too (Estimation from PREPARATION OF BOQ #366 -> ESTI-366).
        src_id = fms_display_id(defn, None, values)
        if src_id != "None":
            task_name = task_name.replace("{task_id}", src_id)
    attachment = files.get("attachment")
    extra = _field_task_columns(defn, defn["raise_form_id"], values, files)
    # tracker_config.raiser_fields (opt-in): the raiser's code as a value
    # (stored with the answers) and in its tasks column.
    if fms_raiser_fields(defn):
        values = fms_raiser_values(defn, values, raiser)
        for k, col in fms_raiser_fields(defn).items():
            if str(values.get(k) or "").strip():
                extra.setdefault(col, values[k])
    for col, v in derived_cols.items():
        extra.setdefault(col, v)
    # For a flow that splits straight after start the row is created at the
    # split step and the split is applied to it at once (it becomes the parent).
    first = plan["to"]
    post = []
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            task_id, doer, deadline = _create_task(
                cur, defn, task_name=task_name, project=project, step_code=first,
                from_code=start_code, now=now, created_at=now, raiser=raiser,
                values=values, remark=remark, attachment=attachment, extra_cols=extra,
                parent=parent_ref, via=plan.get("via"))
            if TASK_ID_TOKEN in task_name:
                # task_name_template "VENDOR-{task_id}": the id exists only now
                task_name = fms_task_name_with_id(task_name, task_id)
                _update_task(cur, defn, task_id, _assign(defn, "tasks", {"task_name": task_name}))
            _store_values(cur, defn, task_id, start_code,
                          {**values, "__source": values.get("__source") or source}, files, raiser)
            _write_update(cur, defn, task_id, task_name, project, start_code, first, None,
                          remark, attachment, now, now, raiser, None, doer, parent=parent_ref)
            for code in plan.get("links") or []:
                post.append(("link", code, task_id))
            if plan["kind"] == "split":
                # Raised straight into a split: the row just made becomes the
                # parent and the split is applied to it.
                task = _fetch_task(cur, defn, task_id, lock=True)
                _apply_plan(cur, defn, task, {**plan, "links": []}, now, values, raiser,
                            remark, None, now, post)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(defn, raiser, "raise", {"task_id": task_id, "source": source})
    if post:
        _run_post_commit(defn, post, raiser)
    return task_id


def fms_submit(fms_key, task_id, decision_label, remark, values, files, emp_code,
               expected_stage=None, at=None):
    """Complete the task's current step.  Returns {"ok", "message", "from",
    "to", "kind", "notes"}; raises FmsError on refusals.
    `at` (opt-in, machine feeds): when the step was done at the source
    (Salesforce's completed_at); task_updates.actual_time and the next
    deadline count from it, never from a future time (fms_event_time)."""
    base = fms_def(fms_key)
    if not base:
        raise FmsError(f"No FMS definition “{fms_key}”.")
    emp = str(emp_code or "").strip().upper()
    values, files = dict(values or {}), dict(files or {})
    remark = (remark or "").strip()
    attachment = files.get("attachment")
    now = fms_event_time(at)
    post = []
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            ver = _task_version(cur, base, task_id)
            defn = base if ver in (None, base["version"]) else (fms_def(fms_key, ver) or base)
            task = _fetch_task(cur, defn, task_id, lock=True)
            if not task:
                raise FmsError(f"Task #{task_id} not found (or cancelled).")
            code = str(task["current_stage"] or "").strip()
            if task["status"] in fms_done_statuses(defn) or task["status"] in (WAITING_STATUS, defn.get("wait_status")):
                raise FmsError(f"Task #{task_id} is {task['status']}.")
            if expected_stage and expected_stage != code:
                raise FmsError(f"Task #{task_id} has already moved on to {code}.")
            st = defn["steps"].get(code)
            if not st:
                raise FmsError(f"Task #{task_id} is at {code}, which this FMS version does not have.")
            if emp not in fms_submitters(defn, task):
                raise FmsError(f"Step {code} of task #{task_id} is not assigned to you.")
            stored_vals = _task_values(cur, defn, task_id)
            is_child = "__parent" in stored_vals
            ctx = _route_ctx(defn, task, {**stored_vals, **values})
            plan = fms_next_step(defn, code, decision_label, is_child=is_child, ctx=ctx)
            opt = plan.get("option") or {}
            if not remark and (not opt or int(opt.get("needs_remark") or 0)
                               or plan["kind"] == "cancel"):
                raise FmsError("Remark is required.")
            if int(opt.get("needs_attachment") or 0) and not attachment:
                raise FmsError(f"An attachment is required for “{opt['label']}”.")
            if st.get("form_id"):
                # "__decision" = the button pressed: a field whose show_if is
                # {"field": "__decision", "in": [...]} is checked only for
                # those decisions (HR Joining's P3 / P4 checklist on 'Yes').
                vv = {**values, DECISION_KEY: plan.get("decision") or decision_label or ""}
                errs = fms_validate_values(defn["forms"].get(int(st["form_id"]), []), vv, files,
                                           projects=fms_project_rows())
                vv.pop(DECISION_KEY, None)
                values.update(vv)
                if errs:
                    raise FmsError(" ".join(errs))
            _store_values(cur, defn, task_id, code, values, files, emp)
            # tracker_config.extension (opt-in): the FMS's own side effects of
            # this submit, inside the transaction; its note joins the remark.
            ext_note, ext_err = ("", None) if plan["kind"] == "cancel" else \
                _run_ext_submit(cur, defn, task, code, plan, {**stored_vals, **values}, emp)
            if ext_note:
                remark = f"{remark}  |  {ext_note}" if remark else ext_note
            created = task.get("created_at") or now
            if is_child:
                pc = _fetch_task(cur, defn, int(stored_vals["__parent"]), visible_only=False)
                created = (pc or {}).get("created_at") or created
            msg = _apply_plan(cur, defn, task, plan, now, {**stored_vals, **values}, emp,
                              remark, attachment, created, post)
            # Step-form answers mapped onto tasks columns (task_column), as the
            # raise form's are at raise; not for a cancel.
            if st.get("form_id") and plan["kind"] != "cancel":
                _update_task(cur, defn, task_id, _assign(
                    defn, "tasks", {}, raw=fms_step_task_columns(defn, st["form_id"], values, files)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(defn, emp, "submit", {"task_id": task_id, "from": code, "to": plan.get("to"),
                                 "decision": plan.get("decision")})
    notes = _run_post_commit(defn, post, emp) if post else []
    notes = [n for n in (ext_note, ext_err) if n] + notes
    return {"ok": True, "from": code, "to": plan.get("to"), "kind": plan["kind"],
            "message": f"Task #{task_id} {msg}.", "notes": notes}


# ── FMS extensions (opt-in, tracker_config.extension) ──────────────────
#  An FMS whose steps drive another system (HR Recruitment -> the careers
#  portal, hrms.*) keeps that code in its own module, which registers an
#  extension under a name; the definition opts in with
#  tracker_config.extension = "<name>".  Pieces (all optional):
#    on_submit(cur, defn, task, from_code, to_code, decision, values, emp)
#        runs inside fms_submit's transaction, after the checks and before
#        the move, on the engine's cursor (a SAVEPOINT: an exception rolls
#        back only the extension's writes, the step still moves, and the
#        error is returned in "notes").  A returned string is appended to the
#        remark written ("<remark>  |  <note>") and returned in "notes".
#        flask.request (the posted form) is available when called from a route.
#    panel(defn, tasks) -> {task_id: context}   for the open tasks the viewer
#        may act on at `steps` (None = every step); rendered with
#        step_template (a file in templates/, inside the submit form, as
#        `panel`, with `task` and `stage`).
#    raise_template  included inside the raise form.
#  A definition without the key, or naming an unregistered extension, runs
#  exactly as before.

_EXTENSIONS = {}


def fms_register_extension(name, on_submit=None, panel=None, step_template=None,
                           raise_template=None, steps=None):
    """Register (or replace) the extension `name` (see above)."""
    _EXTENSIONS[str(name).strip()] = {
        "name": str(name).strip(), "on_submit": on_submit, "panel": panel,
        "step_template": step_template, "raise_template": raise_template,
        "steps": tuple(steps) if steps else None}


def fms_extension(defn):
    """The registered extension a definition opts into, or None."""
    name = str(((defn or {}).get("tracker_config") or {}).get("extension") or "").strip()
    return _EXTENSIONS.get(name) if name else None


def _run_ext_submit(cur, defn, task, code, plan, values, emp):
    """(note, error) of the extension's on_submit (see fms_register_extension)."""
    ext = fms_extension(defn)
    if not ext or not ext.get("on_submit"):
        return "", None
    sp = False
    try:
        cur.execute("SAVEPOINT fms_ext")
        sp = True
    except Exception:
        log.exception("SAVEPOINT for extension %s", ext["name"])
    try:
        note = ext["on_submit"](cur, defn, task, code, plan.get("to"), plan.get("decision"),
                                values, emp)
        return str(note or "").strip(), None
    except Exception as exc:
        log.exception("extension %s on_submit failed (task #%s %s)", ext["name"],
                      task.get("task_id"), code)
        if sp:
            try:
                cur.execute("ROLLBACK TO SAVEPOINT fms_ext")
            except Exception:
                log.exception("ROLLBACK TO SAVEPOINT for extension %s", ext["name"])
        return "", (f"The step was saved, but the {ext['name']} update failed "
                    f"({type(exc).__name__}).")


def fms_extension_panels(defn, tasks):
    """{str(task_id): panel context} from the extension's panel() for
    `tasks` (engine task dicts) at its steps; {} without one or on an error."""
    ext = fms_extension(defn)
    if not ext or not ext.get("panel") or not tasks:
        return {}
    want = [t for t in tasks if not ext["steps"]
            or str(t.get("current_stage") or "").strip() in ext["steps"]]
    if not want:
        return {}
    try:
        got = ext["panel"](defn, want) or {}
    except Exception:
        log.exception("extension %s panel failed", ext["name"])
        return {}
    return {str(k): v for k, v in got.items() if v}


def fms_bulk_enabled(defn):
    """tracker_config.bulk_submit: the FMS offers /fms/<key>/bulk (one step
    submitted for many tasks at once, as FMS Purchase's old bulk complete)."""
    return bool(((defn or {}).get("tracker_config") or {}).get("bulk_submit"))


def fms_bulk_filters(defn):
    """tracker_config.bulk_filters (opt-in): field keys (e.g. ["csq_no",
    "po_no"]) the bulk page shows as a column with its own filter box.
    Each -> {"key", "label", "column"}: the tasks column the field fills
    (or a column of that very name), labelled as its form field.  Pure."""
    keys = ((defn or {}).get("tracker_config") or {}).get("bulk_filters") or []
    if isinstance(keys, str):
        keys = [keys]
    out = []
    for k in keys:
        k = str(k or "").strip()
        if not k:
            continue
        col = fms_field_task_column(defn, k) or k
        if not _IDENT.match(col):
            continue
        label = next((f.get("label") for fs in ((defn or {}).get("forms") or {}).values()
                      for f in fs if f.get("field_key") == k and f.get("label")), None)
        out.append({"key": k, "label": label or k, "column": col})
    return out


def fms_bulk_submit(fms_key, task_ids, decision_label, remark, values, files, emp_code,
                    expected_stage):
    """The same step submit (decision, remark, form answers, files) for many
    tasks, each in its own transaction through fms_submit: one refused or
    failing task never blocks the others.  Every task must still be at
    `expected_stage` and actionable by emp_code.  Returns
    {"done": [(task_id, message)], "failed": [(task_id, reason)]}."""
    done, failed, seen = [], [], set()
    for raw_id in task_ids or []:
        try:
            tid = int(str(raw_id).strip())
        except (TypeError, ValueError):
            continue
        if tid in seen:
            continue
        seen.add(tid)
        try:
            res = fms_submit(fms_key, tid, decision_label, remark, dict(values or {}),
                             dict(files or {}), emp_code, expected_stage=expected_stage)
            done.append((tid, res["message"]))
        except FmsError as e:
            failed.append((tid, str(e)))
        except Exception as e:                      # a DB error on one task
            log.exception("bulk submit %s #%s failed", fms_key, tid)
            failed.append((tid, f"{type(e).__name__}: {e}"))
    return {"done": done, "failed": failed}


def fms_cancel(fms_key, task_id, remark, attachment, emp_code):
    """Cancel a task outright (designers): is_view=0 + status Cancelled + an
    fms_task_cancellations row, open split children too.  False when the task
    is not there or already cancelled."""
    defn = fms_def(fms_key)
    if not defn:
        raise FmsError(f"No FMS definition “{fms_key}”.")
    emp = str(emp_code or "").strip().upper()
    conn = _conn(REG)
    post = []
    try:
        with conn.cursor() as cur:
            task = _fetch_task(cur, defn, task_id, lock=True)
            if not task:
                return False
            _write_update(cur, defn, task_id, task["task_name"], task["project"],
                          task["current_stage"], "Cancelled", "Cancelled", remark, attachment,
                          task["planned_end_time"], datetime.now().replace(microsecond=0),
                          emp, task["actual_doer"], None)
            _cancel_row(cur, defn, task, attachment, remark, emp)
            for cid in _children(cur, defn, task_id):
                child = _fetch_task(cur, defn, cid, lock=True)
                if child and child["status"] not in DONE_STATUSES:
                    _cancel_row(cur, defn, child, attachment,
                                f"Parent #{task_id} cancelled. {remark or ''}", emp)
            post.append(("join_check", None, task_id))
            if _is_linked_child(defn, _task_values(cur, defn, task_id)):
                post.append(("await_check", None, task_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _audit(defn, emp, "cancel", {"task_id": task_id})
    _run_post_commit(defn, post, emp)
    return True


def _audit(defn, emp, action, detail):
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO alcovedb_2024.fms_engine_audit
                                 (emp_code, fms_id, version, action, detail)
                               VALUES (%s, %s, %s, %s, %s)""",
                            (emp, defn.get("fms_id"), defn.get("version"), action,
                             json.dumps(detail, default=str)))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        log.exception("fms audit write failed")


# ══════════════════════════════════════════════════════════════════════════
#  SCHEDULES
# ══════════════════════════════════════════════════════════════════════════



def _ints(csv, lo, hi):
    out = []
    for p in str(csv or "").replace(" ", "").split(","):
        if p.lstrip("-").isdigit() and lo <= int(p) <= hi:
            out.append(int(p))
    return out


def _as_date(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _month_day_hit(d, days):
    last = ((d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)).day
    # A configured day past the month's end (31 in a 30-day month) runs on the last day.
    return any(d.day == min(x, last) for x in days)


def fms_schedule_due(s, now):
    """Slot string ('YYYY-MM-DD') when schedule `s` should fire at `now`,
    else None.  Fires once per due date, at or after at_time (so a missed
    minute is caught up the same day).  weekdays are Mon=0."""
    if int(s.get("is_view", 1) or 0) != 1:
        return None
    d = now.date()
    so, eo = _as_date(s.get("starts_on")), _as_date(s.get("ends_on"))
    if (so and d < so) or (eo and d > eo):
        return None
    at = _as_time(s.get("at_time")) or time(0, 1)
    if now.time() < at:
        return None
    f = (s.get("frequency") or "").lower()
    wds = _ints(s.get("weekdays"), 0, 6)
    mds = _ints(s.get("month_days"), 1, 31)
    mos = _ints(s.get("months"), 1, 12)
    if f == "daily":
        ok = not wds or d.weekday() in wds
    elif f == "weekly":
        ok = d.weekday() in (wds or [0])
    elif f == "monthly":
        ok = _month_day_hit(d, mds or [1])
    elif f == "quarterly":
        ok = d.month in (mos or [1, 4, 7, 10]) and _month_day_hit(d, mds or [1])
    elif f == "yearly":
        ok = d.month in (mos or [1]) and _month_day_hit(d, mds or [1])
    elif f == "custom":
        ok = ((not wds or d.weekday() in wds) and (not mds or _month_day_hit(d, mds))
              and (not mos or d.month in mos) and bool(wds or mds or mos))
    else:
        ok = False
    if not ok:
        return None
    slot = d.isoformat()
    return None if str(s.get("last_slot") or "") == slot else slot


def fms_task_name_from_template(template, d):
    """{Mon} Nov  {MM} 11  {YY} 26  {YYYY} 2026  {DD} 01"""
    subs = {"Mon": MONTHS[d.month - 1], "MM": f"{d.month:02d}", "YY": f"{d.year % 100:02d}",
            "YYYY": str(d.year), "DD": f"{d.day:02d}"}
    return re.sub(r"\{(Mon|MM|YYYY|YY|DD)\}", lambda m: subs[m.group(1)], str(template or ""))


def _default_claim(job, slot):
    import sys
    for name in ("APP", "__main__"):
        A = sys.modules.get(name)
        fn = getattr(A, "_claim_scheduled_run", None) if A else None
        if fn:
            return fn(job, slot)
    log.warning("fms_schedule_tick: _claim_scheduled_run not found; running unclaimed")
    return True


def fms_schedule_tick(claim=None, now=None):
    """Raise every due fms_schedule task.  Each (schedule, slot) is claimed
    through APP.py's _claim_scheduled_run so one server/worker raises it.
    Returns [(schedule_id, task_id), ...]."""
    claim = claim or _default_claim
    now = now or datetime.now()
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT s.*, d.fms_key FROM alcovedb_2024.fms_schedule s
                             JOIN alcovedb_2024.fms_definition d ON d.fms_id = s.fms_id
                            WHERE s.is_view = 1 AND d.is_view = 1 AND d.status = 'published'
                              AND FIND_IN_SET('schedule', d.raise_modes) > 0""")
            rows = cur.fetchall()
    finally:
        conn.close()
    made = []
    for s in rows:
        slot = fms_schedule_due(s, now)
        if not slot or not claim(f"fms_sched_{s['schedule_id']}", slot):
            continue
        try:
            tid = _schedule_raise(s, _as_date(slot))
            if tid:
                made.append((s["schedule_id"], tid))
        except Exception:
            log.exception("fms schedule %s failed", s.get("schedule_id"))
            continue
        _schedule_mark(s, slot)
    try:
        fms_handoff_sweep()          # only tasks-creation.py ticks; safe to run twice
    except Exception:
        log.exception("fms hand-off sweep failed")
    return made


def _schedule_existing(s, task_name):
    """Visible tasks of the schedule's FMS with that task_name — and, when
    the schedule has a project (a stream letter), that project."""
    defn = fms_def(s["fms_key"])
    if not defn:
        return 0
    nm, pc = _col(defn, "tasks", "task_name") or "task_name", _col(defn, "tasks", "project")
    vis = _col(defn, "tasks", "is_view")
    where, args = [f"`{nm}` = %s"], [task_name]
    proj = str(s.get("project") or "").strip()
    if proj and pc:
        where.append(f"`{pc}` = %s")
        args.append(fms_task_project(proj, fms_project_rows(), defn.get("project_values"),
                                     allow_alias=True) or proj)
    if vis:
        where.append(f"`{vis}` = 1")
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS n FROM {_qt(defn, 'tasks')} WHERE "
                        + " AND ".join(where), tuple(args))
            return int((cur.fetchone() or {}).get("n") or 0)
    finally:
        conn.close()


def _schedule_raise(s, d, raiser=None, check_existing=None):
    """Raise schedule `s` for slot date `d` (task name from the template,
    slot stored as __slot).  With skip_if_exists (or check_existing) a
    task already there with the same name (+ project) is not raised again:
    returns None."""
    name = fms_task_name_from_template(s["task_name_template"], d)
    if check_existing if check_existing is not None else int(s.get("skip_if_exists") or 0):
        if _schedule_existing(s, name):
            log.info("fms schedule %s: %s already exists, skipped", s.get("schedule_id"), name)
            return None
    return fms_raise(s["fms_key"], name, s.get("project") or "", _jload(s.get("values"), {}) or {},
                     None, raiser or s.get("raiser_emp_code") or "SYSTEM", source="schedule", slot=d)


def _schedule_mark(s, slot):
    """last_slot := slot (never moved backwards by a catch-up)."""
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE alcovedb_2024.fms_schedule SET last_slot = %s
                            WHERE schedule_id = %s AND (last_slot IS NULL OR last_slot < %s)""",
                        (slot, s["schedule_id"], slot))
        conn.commit()
    finally:
        conn.close()


def fms_schedule_slots(s, since, until):
    """Pure: the slot dates schedule `s` was due on in [since, until]
    (ignores last_slot) — the missed runs an admin may catch up."""
    out, d = [], _as_date(since)
    end = _as_date(until)
    if not d or not end:
        return out
    probe = dict(s, last_slot=None)
    for _ in range(800):
        if d > end:
            break
        if fms_schedule_due(probe, datetime.combine(d, time(23, 59))):
            out.append(d)
        d += timedelta(days=1)
    return out


def fms_schedule_fire(schedule_id, slot_date, emp_code="SYSTEM", force=False, claim=None):
    """Raise a schedule's slot now — the catch-up for a missed run (the old
    monthly job's backfill).  Refused when a task with that name (+ the
    schedule's project) already exists, unless `force`; a slot the minute
    tick claimed but failed to raise is raised.  Returns {"ok", "task_id",
    "message"}."""
    d = _as_date(slot_date)
    if not d:
        raise FmsError("Give the slot date (YYYY-MM-DD).")
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT s.*, d.fms_key FROM alcovedb_2024.fms_schedule s
                             JOIN alcovedb_2024.fms_definition d ON d.fms_id = s.fms_id
                            WHERE s.schedule_id = %s AND s.is_view = 1 AND d.is_view = 1""",
                        (int(schedule_id),))
            s = cur.fetchone()
    finally:
        conn.close()
    if not s:
        raise FmsError(f"No schedule #{schedule_id}.")
    name = fms_task_name_from_template(s["task_name_template"], d)
    if not force and _schedule_existing(s, name):
        return {"ok": False, "task_id": None,
                "message": f"{name} already exists" + (f" for {s['project']}" if s.get("project") else "")
                           + " — not raised again."}
    # The tick claims a slot BEFORE it raises, so a raise that failed leaves
    # the slot claimed with no task (Assets Liability, 1-Dec-2026) and the
    # claim alone used to refuse every catch-up. No task of that name (+
    # project) exists - checked above - so raising it is not a duplicate.
    claimed = (claim or _default_claim)(f"fms_sched_{s['schedule_id']}", d.isoformat())
    if not claimed and not force:
        log.warning("fms schedule %s: slot %s was claimed but %s does not exist - raising it",
                    s["schedule_id"], d.isoformat(), name)
    tid = _schedule_raise(s, d, raiser=s.get("raiser_emp_code") or "SYSTEM", check_existing=False)
    _schedule_mark(s, d.isoformat())
    _audit(fms_def(s["fms_key"]) or {}, str(emp_code or "SYSTEM").upper(), "schedule_fire",
           {"schedule_id": s["schedule_id"], "slot": d.isoformat(), "task_id": tid, "force": bool(force)})
    return {"ok": True, "task_id": tid, "message": f"Raised {name} as task #{tid}."}


# ══════════════════════════════════════════════════════════════════════════
#  ROUTES
# ══════════════════════════════════════════════════════════════════════════

def _login_redirect():
    try:
        return redirect(url_for("login"))
    except Exception:
        return redirect("/")


def _route_def(fms_key):
    if fms_key in RESERVED_KEYS:
        abort(404)
    try:
        defn = fms_def(fms_key)
    except Exception:
        current_app.logger.exception("fms_def %s", fms_key)
        abort(503)
    if not defn or defn["status"] == "retired":
        abort(404)
    return defn


def _app_module(attr="s3_upload_bytes"):
    """APP.py's module object.  Normally sys.modules['APP']; when the app is
    started as `python APP.py` it is '__main__' instead, so both are tried
    and the first that really is APP (has `attr`) wins."""
    for name in ("APP", "__main__"):
        A = sys.modules.get(name)
        if A is not None and hasattr(A, attr):
            return A
    return None


def _upload(fms_key, field):
    """Stored path ('fms_uploads/...') of the file chosen in `field`, None
    when no file was chosen.  A file that WAS chosen but could not be stored
    raises FmsError, so the caller moves nothing (fms_common._save_upload
    logs the reason: S3 not configured, or the upload itself failed)."""
    f = request.files.get(field)
    if not f or not f.filename:
        return None
    path = _save_upload(f"fms_{fms_key}", field)
    if not path:
        current_app.logger.error("fms %s: upload of %r (field %s) failed; nothing saved",
                                 fms_key, f.filename, field)
        raise FmsError(f"The file “{f.filename}” could not be uploaded to file storage, so "
                       "nothing was saved and the task did not move. Please try again; if it "
                       "keeps failing, tell IT.")
    return path


def _form_values(fields):
    """Read a form's answers (inputs named f_<field_key>) and upload its files.
    Raises FmsError when a chosen file could not be stored."""
    vals, files = {}, {}
    fms_key = (request.view_args or {}).get("fms_key", "x")
    for f in fields:
        name = "f_" + f["field_key"]
        if f["type"] == "file":
            p = _upload(fms_key, name)
            if p:
                files[f["field_key"]] = p
        elif f["type"] == "multiselect":
            vals[f["field_key"]] = ",".join(v.strip() for v in request.form.getlist(name) if v.strip())
        else:
            v = request.form.get(name)
            if v is not None:
                vals[f["field_key"]] = v.strip()
    return vals, files


# ── attachments ──────────────────────────────────────────────────────────

def fms_file_rel(path):
    """A stored attachment path as 'fms_uploads/...' (the S3 key minus
    'static/').  Bare file names are legacy fms_uploads files."""
    r = str(path or "").strip().replace("\\", "/").lstrip("/")
    if not r:
        return None
    if "/static/fms_uploads/" in "/" + r:
        # an absolute server path the legacy step tables stored
        # (/home/.../static/fms_uploads/<name>): the part from static/ on
        r = r[("/" + r).rindex("/static/fms_uploads/"):]
    if r.startswith("static/"):
        r = r[len("static/"):]
    if not r.startswith("fms_uploads/"):
        r = "fms_uploads/" + r
    return r


def fms_file_url(path, fms_key=None):
    """Link for a stored attachment: the engine's streaming route (S3), or
    the value itself when it already is a URL."""
    r = str(path or "").strip()
    if not r:
        return ""
    if r.lower().startswith(("http://", "https://")):
        return r
    key = fms_key or (request.view_args or {}).get("fms_key") or "file"
    return url_for("fms_engine.attachment", fms_key=key, rel=fms_file_rel(r))


_NO_FILE = {"", "-", "--", "none", "null", "na", "n/a"}   # old rows' "no attachment"


def fms_paths(value):
    """Comma-separated stored paths -> list (blank and placeholder parts such
    as the '-' older FMS wrote for "no attachment" dropped)."""
    if not value:
        return []
    parts = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return [str(p).strip() for p in parts if str(p or "").strip().lower() not in _NO_FILE]


def fms_pipe_files(value, base_url):
    """Pure: absolute URLs of the files in a 'folder|a.pdf|b.jpg' value (or a
    bare single path), relative to base_url (another app's static/ root, as
    the Alcove Milaap vendor app stores them). A value already a URL is kept."""
    s = str(value or "").strip()
    if not s or s.lower() in _NO_FILE:
        return []
    if s.lower().startswith(("http://", "https://")):
        return [s]
    base = str(base_url or "").rstrip("/") + "/"
    parts = [p.strip().replace("\\", "/") for p in s.split("|")]
    parts = [p for p in parts if p]

    def url(path):
        path = path.lstrip("/")
        if path.startswith("static/"):
            path = path[len("static/"):]
        return base + quote(path)

    if len(parts) == 1:
        return [url(parts[0])]
    folder = parts[0].strip("/")
    return [url(f"{folder}/{n}") for n in parts[1:]]


def fms_task_files(defn, raw):
    """tracker_config.attachment_base_url (opt-in): the files a tasks row's
    attachment column holds in the 'folder|a|b' form, as absolute URLs
    (fms_file_url keeps URLs as they are). [] when not configured."""
    base = str((defn.get("tracker_config") or {}).get("attachment_base_url") or "").strip()
    if not base or not raw:
        return []
    col = _col(defn, "tasks", "attachment_path")
    return fms_pipe_files(raw.get(col), base) if col else []


@fms_bp.context_processor
def _fms_template_helpers():
    return {"fms_file_url": fms_file_url, "fms_paths": fms_paths}


def _file_missing(rel):
    html = render_template("fms_engine/file_missing.html", rel=rel)
    return html, 404


def fms_attachment_candidates(rel, legacy_folder=None):
    """Pure: the 'fms_uploads/...' paths the attachment route tries, in
    order.  A two-part 'fms_uploads/<name>' also tries
    '<legacy_upload_folder>/<name>' (tracker_config.legacy_upload_folder,
    e.g. "fms_uploads/fms_amendment_requisition_all_project": the old code
    saved the file there but stored the path without the folder)."""
    out = [rel]
    parts = str(rel or "").split("/")
    lf = str(legacy_folder or "").strip().replace("\\", "/").strip("/")
    if lf.startswith("static/"):
        lf = lf[len("static/"):]
    if (len(parts) == 2 and lf and lf.startswith("fms_uploads/")
            and not any(p in ("", ".", "..") for p in lf.split("/"))):
        alt = f"{lf}/{parts[1]}"
        if alt != rel:
            out.append(alt)
    return out


def _find_stored_attachment(fms_key, name):
    """The single stored 'fms_uploads/<folder>/<name>' path of this FMS that
    ends in `name` (tasks, task_updates, fms_task_value), else None."""
    try:
        defn = fms_def(fms_key)
        db = defn["task_db"]
        like = "%/" + name.replace("%", "").replace("_", "\\_")
        found = set()
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                for table in ("tasks", "task_updates"):
                    col = _col(defn, table, "attachment_path")
                    if not col:
                        continue
                    cur.execute(f"SELECT DISTINCT `{col}` AS p FROM {_q(db, _tbl(defn, table))} "
                                f"WHERE `{col}` LIKE %s LIMIT 5", (like,))
                    for r in cur.fetchall():
                        for p in fms_paths(r["p"]):
                            if p.endswith("/" + name):
                                found.add(fms_file_rel(p))
                cur.execute("""SELECT DISTINCT file_path AS p FROM alcovedb_2024.fms_task_value
                                WHERE task_db = %s AND file_path LIKE %s LIMIT 5""", (db, like))
                for r in cur.fetchall():
                    if r["p"]:
                        found.add(fms_file_rel(r["p"]))
        finally:
            conn.close()
        if len(found) == 1:
            return found.pop()
        log.warning("fms file %s/%s: %d stored matches", fms_key, name, len(found))
    except Exception:
        log.exception("fms file lookup %s/%s failed", fms_key, name)
    return None


@fms_bp.route("/<fms_key>/file/<path:rel>")
def attachment(fms_key, rel):
    """Stream one attachment from S3 (key static/<rel>), inline.  Only
    fms_uploads/ is served.  Any failure -> a clear 404 page, logged with the
    key so a missing object can be traced."""
    if "emp_code" not in session:
        return _login_redirect()
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    parts = rel.split("/")
    if (fms_key in RESERVED_KEYS or not rel.startswith("fms_uploads/") or len(parts) < 2
            or any(p in ("", ".", "..") for p in parts)):
        return _file_missing(rel)
    if len(parts) == 2:
        # A link without the FMS folder (seen in production: the folder was
        # dropped somewhere between page and route). Find the one stored path
        # of this FMS that ends in that file name and serve it.
        full = _find_stored_attachment(fms_key, parts[-1])
        if full:
            rel = full
            parts = rel.split("/")
    try:
        legacy = (fms_def(fms_key) or {}).get("tracker_config", {}).get("legacy_upload_folder")
    except Exception:
        legacy = None
    data, A = None, _app_module()
    for cand in fms_attachment_candidates(rel, legacy):
        cparts = cand.split("/")
        key = "static/" + cand
        try:
            if A is not None and getattr(A, "s3_enabled", lambda: False)():
                data = A.s3_download_bytes(key)
            else:
                # No S3 (a dev box): the local static folder is the only store.
                log.warning("fms file %s: S3 not available (APP module %s); trying local disk",
                            key, "found" if A is not None else "not found")
                with open(os.path.join(current_app.static_folder or "static", *cparts), "rb") as fh:
                    data = fh.read()
        except Exception:
            log.exception("fms file: could not read %s (fms %s)", key, fms_key)
            data = None
        if data is not None:
            parts = cparts
            break
    if data is None:
        return _file_missing(rel)
    mt = mimetypes.guess_type(parts[-1])[0] or "application/octet-stream"
    return send_file(io.BytesIO(data), mimetype=mt, as_attachment=False,
                     download_name=parts[-1], max_age=0)


# ── task lists ───────────────────────────────────────────────────────────

def _list_tasks(defn, scope, emp, limit=1000, only_id=None):
    """Visible tasks, newest first.  scope: 'all', 'pending', 'mine' (pending
    and doer/pool), 'involved' (any status; doer/pool, raiser or HOD of the
    doer - not the HOD with tracker_config.hide_from_doer_hod).  Each row carries doer_name, hod_name (live), step_title, overdue.
    only_id: just that task, if this user may see it (else [])."""
    db = defn["task_db"]
    tid = _col(defn, "tasks", "task_id") or "task_id"
    doer, pool = _col(defn, "tasks", "actual_doer"), _col(defn, "tasks", "pool")
    st, vis = _col(defn, "tasks", "status"), _col(defn, "tasks", "is_view")
    created = _col(defn, "tasks", "created_by")
    where, args = [], []
    if vis:
        where.append(f"t.`{vis}` = 1")
    if only_id is not None:
        where.append(f"t.`{tid}` = %s")
        args.append(int(only_id))
    scoped = fms_scope_codes(defn)
    cs = _col(defn, "tasks", "current_stage")
    if scoped is not None and cs:
        # tracker_config.stage_scope: only this definition's rows of a
        # schema it shares with other definitions.
        where.append(f"TRIM(t.`{cs}`) IN ({','.join(['%s'] * len(scoped))})")
        args.extend(scoped)
    if scope in ("mine", "pending") and st:
        where.append(f"COALESCE(t.`{st}`, '') NOT IN ({','.join(repr(x) for x in fms_done_statuses(defn))})")
    if scope in ("mine", "involved"):
        conds = []
        if doer:
            conds.append(f"UPPER(TRIM(t.`{doer}`)) = %s")
            args.append(emp)
        if pool:
            conds.append(f"FIND_IN_SET(%s, REPLACE(UPPER(t.`{pool}`), ' ', '')) > 0")
            args.append(emp)
        if scope == "involved":
            if created:
                conds.append(f"UPPER(TRIM(t.`{created}`)) = %s")
                args.append(emp)
            if doer and not (defn.get("tracker_config") or {}).get("hide_from_doer_hod"):
                # tracker_config.hide_from_doer_hod (opt-in; HR Exit, 13-Nov-2026:
                # Ajay Kumar Shroff saw an exit at ADD2 on Saurabh Baid, whose
                # HOD he is): only doer / pool / raiser see the task.
                conds.append(f"UPPER(TRIM(COALESCE(alcovedb_2024.emp_hod(t.`{doer}`), ''))) = %s")
                args.append(emp)
        where.append("(" + (" OR ".join(conds) or "0") + ")")
    sel = ""
    if doer:
        sel = (f", alcovedb_2024.emp_name(t.`{doer}`) AS _doer_name"
               f", alcovedb_2024.emp_names(alcovedb_2024.emp_hod(t.`{doer}`)) AS _hod_name")
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            cols = _select_without_blobs(cur, db, _tbl(defn, "tasks")) or "t.*"
            sql = (f"SELECT {cols}{sel} FROM {_qt(defn, 'tasks')} t"
                   + (" WHERE " + " AND ".join(where) if where else "")
                   + f" ORDER BY t.`{tid}` DESC LIMIT %s")
            cur.execute(sql, tuple(args) + (int(limit),))
            rows = cur.fetchall()
    finally:
        conn.close()
    now = datetime.now()
    out = []
    for r in rows:
        t = _norm_task(defn, r)
        t["doer_name"] = r.get("_doer_name") or t["actual_doer"] or ""
        t["hod_name"] = r.get("_hod_name") or ""
        step = defn["steps"].get(str(t["current_stage"] or "").strip())
        t["step_title"] = (step or {}).get("title") or ""
        if (step or {}).get("type") == "stop" and t["status"] not in fms_done_statuses(defn):
            # At a stop step = finished, whatever an old row says (owner,
            # 06-Nov-2026: "don't show stop tasks ... only pending").
            t["status"] = "Stopped"
            if scope in ("mine", "pending"):
                continue
        pet = t["planned_end_time"]
        t["overdue"] = bool(isinstance(pet, datetime) and pet < now
                            and t["status"] not in fms_done_statuses(defn))
        out.append(t)
    return out


def _chunks(seq, n):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _task_extras(defn, task_ids):
    """For the listed tasks, in one connection:
    {"updates": {tid: [task_updates rows, oldest first]},
     "values":  {tid: {field_key: value or [file paths]}}  (earliest answer per
                key = the raise answer; a split child inherits its parent's),
     "versions": {tid: version}}.  Keys are str(task_id)."""
    out = {"updates": {}, "values": {}, "versions": {}}
    ids = [i for i in task_ids if i is not None]
    if not ids:
        return out
    db = defn["task_db"]
    order = _col(defn, "task_updates", "update_id") or _col(defn, "task_updates", "actual_time")
    raw_vals = {}
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            for chunk in _chunks(ids, 500):
                ph = ",".join(["%s"] * len(chunk))
                if (defn.get("cols") or {}).get("task_updates"):
                    tu_id = _tu_key(defn)[0]
                    cur.execute(f"SELECT * FROM {_qt(defn, 'task_updates')} WHERE `{tu_id}` IN ({ph})"
                                + (f" ORDER BY `{order}`" if order else ""), tuple(chunk))
                    for u in cur.fetchall():
                        out["updates"].setdefault(str(u.get(tu_id)), []).append(u)
                cur.execute(f"""SELECT task_id, version FROM alcovedb_2024.fms_task_version
                                 WHERE task_db = %s AND task_id IN ({ph})""", (db, *chunk))
                for r in cur.fetchall():
                    out["versions"][str(r["task_id"])] = r["version"]
            pending = [str(i) for i in ids]
            seen = set()
            while pending:
                batch = [p for p in pending if p not in seen]
                pending = []
                if not batch:
                    break
                seen.update(batch)
                for chunk in _chunks(batch, 500):
                    ph = ",".join(["%s"] * len(chunk))
                    cur.execute(f"""SELECT id, task_id, field_key, value, file_path
                                      FROM alcovedb_2024.fms_task_value
                                     WHERE task_db = %s AND task_id IN ({ph}) AND is_view = 1
                                     ORDER BY id""", (db, *chunk))
                    for r in cur.fetchall():
                        raw_vals.setdefault(str(r["task_id"]), []).append(r)
                for tid in batch:
                    par = next((r["value"] for r in raw_vals.get(tid, [])
                                if r["field_key"] == "__parent"), None)
                    if par and str(par).isdigit() and str(par) not in seen:
                        pending.append(str(par))
    finally:
        conn.close()

    def vals_for(tid, depth=0):
        rows = raw_vals.get(tid, [])
        res = {}
        par = next((r["value"] for r in rows if r["field_key"] == "__parent"), None)
        if par and str(par).isdigit() and depth < 5:
            res.update(vals_for(str(par), depth + 1))
        own = {}
        for r in rows:
            k = r["field_key"]
            if r["value"] is not None:
                own.setdefault(k, r["value"])
            elif r["file_path"]:
                cur_v = own.get(k)
                if cur_v is None:
                    own[k] = [r["file_path"]]
                elif isinstance(cur_v, list):
                    cur_v.append(r["file_path"])
        res.update(own)
        return res

    for i in ids:
        out["values"][str(i)] = vals_for(str(i))
        # latest cross-FMS marks with their ids (§10): {key: (id, value)}
        out.setdefault("marks", {})[str(i)] = {
            r["field_key"]: (int(r.get("id") or 0), r["value"]) for r in raw_vals.get(str(i), [])
            if r["field_key"] in XFMS_MARKS}
    return out


def _start_codes(defn):
    return {c for c, s in defn["steps"].items() if s["type"] == "start"}


def _split_updates(defn, updates):
    """(raise_row or None, [solver rows]) — the raise row is the first
    task_updates row when it leaves a start step (or has no from_stage)."""
    if not updates:
        return None, []
    first = updates[0]
    frm = str(_get(defn, "task_updates", first, "from_stage", first.get("from_stage")) or "").strip()
    if not frm or frm in _start_codes(defn):
        return first, list(updates[1:])
    return None, list(updates)


def fms_submitters(defn, task):
    """Who may submit the task's current step: its actual doer, the FMS's super
    users and the All Access Admins (role 'admin'), plus the pool MINUS
    view-only designers unless the step itself names them as primary /
    secondary (incl. project-wise doers). In-flight
    tasks carry old pools that list oversight ids; they never act from those.
    tracker_config.submit_doer_only: of the pool, only the codes the step
    names may submit (the rest of the stored pool only sees the task)."""
    st = (defn.get("steps") or {}).get(str(task.get("current_stage") or "").strip()) or {}
    named = set(_codes(st.get("primary_emp_code"))) | set(_codes(st.get("secondary_emp_codes")))
    for pd in (st.get("project_doers") or {}).values():
        named |= set(_codes(pd.get("primary_emp_code"))) | set(_codes(pd.get("secondary_emp_codes")))
    acc = _load_access()
    # All Access Admins (the 'admin' role) submit any step of any FMS (owner,
    # 04-Dec-2026); designers who are not admins still only view.
    oversight = acc["designer"] - acc["admin"] - named
    supers = acc["fms"].get(int(defn.get("fms_id") or 0), {}).get("superuser", set()) | acc["admin"]
    pool = set(_codes(task.get("pool"))) - oversight
    if (defn.get("tracker_config") or {}).get("submit_doer_only"):
        # tracker_config.submit_doer_only (opt-in; Sales Booking / Direct
        # Client Walk-In): rows written by DB triggers carry a VISIBILITY pool
        # (doer + HOD + oversight ids) in which only the doer acted. Only the
        # pool members the step itself names (its secondaries) may submit.
        pool &= named
    return set(_codes(task.get("actual_doer"))) | pool | supers


def _can_act(defn, task, emp):
    """fms_submit's own check: a work step, open, and emp may submit it."""
    step = defn["steps"].get(str(task.get("current_stage") or "").strip())
    allowed = fms_submitters(defn, task)
    return bool(step and fms_is_work_step(step)
                and task.get("status") not in fms_done_statuses(defn)
                and task.get("status") not in (WAITING_STATUS, defn.get("wait_status"))
                and emp in allowed)


def _task_defn(defn, ver):
    """The definition a task runs on (it finishes on the version it began on)."""
    if ver in (None, defn["version"]):
        return defn
    try:
        return fms_def(defn["fms_key"], ver) or defn
    except Exception:
        current_app.logger.exception("fms_def %s v%s", defn["fms_key"], ver)
        return defn


def _raise_fields(defn, emp=None):
    """The raise form's fields as shown: with tracker_config.fixed_project
    the project field is hidden (fms_raise writes the fixed name); options
    read from a doer map are resolved (for `emp` where they say "mine")."""
    fields = defn["forms"].get(int(defn.get("raise_form_id") or 0), [])
    if fms_fixed_project(defn):
        fields = [f for f in fields if f.get("type") != "project"]
    if any(isinstance(f.get("options"), dict) for f in fields):
        fields = _resolve_field_options(defn, fields, emp)
    return fields


def fms_fixed_project(defn):
    """tracker_config.fixed_project (an fms_project name) or None."""
    v = str((defn.get("tracker_config") or {}).get("fixed_project") or "").strip()
    return v or None


_TYPE_KEY = re.compile(r"type|nomenclature|category", re.I)


def _type_field(defn):
    """The raise-form field that is this FMS's 'type' (a select whose key or
    label says type / nomenclature / category), else None."""
    for f in _raise_fields(defn):
        if f["type"] in ("select", "yesno") and (
                _TYPE_KEY.search(f["field_key"] or "") or _TYPE_KEY.search(f.get("label") or "")):
            return f
    return None


def _field_display(f, raw_value, task_raw):
    """A raise-form field's shown value: the fms_task_value answer, else the
    tasks column it is mapped to.  Files -> list of paths."""
    v = raw_value
    if v is None and f.get("task_column"):
        v = (task_raw or {}).get(f["task_column"])
    if f["type"] == "file":
        return fms_paths(v)
    if f["type"] == "multiselect" and isinstance(v, str):
        return ", ".join(x for x in v.split(",") if x)
    if isinstance(v, datetime):
        return v.strftime("%d-%b-%Y %H:%M")
    return "" if v is None else v


def _back_url():
    for ep in ("dashboard", "home", "index"):
        try:
            return url_for(ep)
        except Exception:
            continue
    return "/"


def _journey_url(defn, task_id=None):
    """The central FMS Task Journey page (APP.py /task_tracker_fms_all) for
    this FMS (and task).  The FMS is named as FMS_DATABASES names its
    schema; engine FMS missing there are added by APP's own lookup."""
    A = _app_module("FMS_DATABASES")
    name = defn["title"]
    if A is not None:
        hit = (getattr(A, "FMS_DATABASES", {}) or {}).get(defn["task_db"])
        if hit and hit.get("name"):
            name = hit["name"]
    q = {"fms": name, "db": defn["task_db"]}
    if task_id is not None:
        q["task_id"] = task_id
    try:
        base = url_for("task_tracker_fms_all")
    except Exception:
        base = "/task_tracker_fms_all"
    return base + "?" + urlencode(q)


def _visible_scope(defn, emp):
    return "all" if fms_can_view_all(defn, emp) else "involved"


def fms_xfms_badges(defn, task, marks, titles=None, targets=None):
    """Pure: the cross-FMS lines a dashboard / task page shows for a task
    (§10).  `marks` = {mark: (id, value)} (latest per key); `titles` =
    {fms_key: title}; `targets` = {(key, id): {"current_stage", "status"}}.
      {"with": {"key", "task_id", "title", "step", "status"} | {"pending": True, ...},
       "from": {"key", "task_id", "title"},
       "returned": {"key", "task_id", "title"}}  (keys present only when they apply)."""
    titles, targets, marks = titles or {}, targets or {}, marks or {}
    out = {}
    nm = lambda k: _FMS_PREFIX.sub("", str(titles.get(k) or k)).strip()  # noqa: E731
    step = (defn.get("steps") or {}).get(str(task.get("current_stage") or "").strip())
    if fms_link_waits(step) and _xfms_waiting_at(defn, task, step["step_code"]):
        wid = (marks.get("__waiting") or (0, None))[0]
        lid, lval = marks.get("__linked") or (0, None)
        m = _SOURCE_RE.match(str(lval or ""))
        tkey = step.get("link_fms_key") or ""
        if m and lid > wid:
            t = targets.get((m.group(1), int(m.group(2)))) or {}
            out["with"] = {"key": m.group(1), "task_id": int(m.group(2)), "title": nm(m.group(1)),
                           "step": t.get("current_stage") or "", "status": t.get("status") or ""}
        else:
            out["with"] = {"key": tkey, "task_id": None, "title": nm(tkey), "pending": True,
                           "step": "", "status": ""}
    m = _SOURCE_RE.match(str((marks.get("__source") or (0, None))[1] or ""))
    if m:
        out["from"] = {"key": m.group(1), "task_id": int(m.group(2)), "title": nm(m.group(1))}
    m = _SOURCE_RE.match(str((marks.get("__returned_from") or (0, None))[1] or ""))
    frm = (defn.get("steps") or {}).get(str(task.get("from_stage") or "").strip())
    if m and fms_link_waits(frm):
        out["returned"] = {"key": m.group(1), "task_id": int(m.group(2)), "title": nm(m.group(1))}
    return out


def _xfms_info(defn, tasks, ext):
    """{str(task_id): fms_xfms_badges(...)} with the other FMS's titles and
    the current step of every task a waiting task is with (one query per
    other FMS).  {} when no task has a cross-FMS mark (the usual case)."""
    marks = ext.get("marks") or {}
    if not any(marks.values()):
        return {}
    want = {}
    keys = set()
    for t in tasks:
        mk = marks.get(str(t["task_id"])) or {}
        for k in ("__linked", "__source", "__returned_from"):
            m = _SOURCE_RE.match(str((mk.get(k) or (0, None))[1] or ""))
            if m:
                keys.add(m.group(1))
                if k == "__linked":
                    want.setdefault(m.group(1), set()).add(int(m.group(2)))
    titles, targets = {}, {}
    for k in keys:
        try:
            d = fms_def(k)
        except Exception:
            d = None
        if d:
            titles[k] = d["title"]
    for k, ids in want.items():
        d = fms_def(k)
        if not d or not ids:
            continue
        tid = _col(d, "tasks", "task_id") or "task_id"
        cs, ss = _col(d, "tasks", "current_stage"), _col(d, "tasks", "status")
        try:
            conn = _conn(REG)
            try:
                with conn.cursor() as cur:
                    ph = ",".join(["%s"] * len(ids))
                    cur.execute(f"""SELECT `{tid}` AS i, {f'`{cs}`' if cs else 'NULL'} AS c,
                                           {f'`{ss}`' if ss else 'NULL'} AS s
                                      FROM {_qt(d, 'tasks')} WHERE `{tid}` IN ({ph})""", tuple(ids))
                    for r in cur.fetchall():
                        targets[(k, int(r["i"]))] = {"current_stage": r["c"], "status": r["s"]}
            finally:
                conn.close()
        except Exception:
            log.exception("cross-FMS target read %s failed", k)
    out = {}
    for t in tasks:
        key = str(t["task_id"])
        tdefn = _task_defn(defn, (ext.get("versions") or {}).get(key))
        b = fms_xfms_badges(tdefn, t, marks.get(key), titles, targets)
        if b:
            out[key] = b
    return out


def _source_task_files(ext, keys):
    """({task key: [{"path", "label"}]}, {task key: [raise file paths]}) --
    for a task handed over by another
    FMS (fms_task_value __source "<fms_key>#<id>"), that source task's latest
    uploaded file, labelled "<FMS> #id · step · time". Read live from the
    source task, so a task handed over before the hand-off carried files
    (or whose hand-off step had no new upload, e.g. BOQ P6 after BP5) still
    shows the BOQ file in Solver Attachments (owner request, 04-Nov-2026).
    One source task can hand over SEVERAL tasks (an Estimation sent back
    through RB is handed over again: BOQ #340 -> Estimation #343, #377,
    #409), so each source id maps to a LIST of task keys; a single key per
    id left the newest hand-off with no files (07-Nov-2026)."""
    by_src = {}
    for key in keys:
        m = _SOURCE_RE.match(str((ext["values"].get(key) or {}).get("__source") or "").strip())
        if m:
            by_src.setdefault(m.group(1), {}).setdefault(int(m.group(2)), []).append(key)
    out, raised = {}, {}
    for skey, ids in by_src.items():
        try:
            sdefn = fms_def(skey)
        except Exception:
            sdefn = None
        if not sdefn or not (sdefn.get("cols") or {}).get("task_updates"):
            continue
        # The source task's RAISE files (its raise form's file fields, e.g.
        # BOQ P1's tg_attachment, then its raise step's attachment): the
        # receiving task's Raiser Attachment column shows these.
        try:
            conn = _conn(REG)
            try:
                with conn.cursor() as cur:
                    for chunk in _chunks(sorted(ids), 500):
                        ph = ",".join(["%s"] * len(chunk))
                        cur.execute(f"""SELECT task_id AS sid, file_path FROM alcovedb_2024.fms_task_value
                                         WHERE task_db = %s AND task_id IN ({ph}) AND is_view = 1
                                           AND step_code = 'START' AND file_path IS NOT NULL
                                           AND TRIM(file_path) <> '' ORDER BY id""",
                                    (sdefn["task_db"], *chunk))
                        for r in cur.fetchall():
                            for k in ids[int(r["sid"])]:
                                lst = raised.setdefault(k, [])
                                for p in fms_paths(r["file_path"]):
                                    if p not in lst:
                                        lst.append(p)
            finally:
                conn.close()
        except Exception:
            log.exception("source raise files %s failed", skey)
        acol = _col(sdefn, "task_updates", "attachment_path")
        if not acol:
            continue
        tu_id, _f = _tu_key(sdefn)
        order = _col(sdefn, "task_updates", "update_id") or _col(sdefn, "task_updates", "actual_time")
        fcol = _col(sdefn, "task_updates", "from_stage")
        tcol = _col(sdefn, "task_updates", "to_stage")
        acol_t = _col(sdefn, "task_updates", "actual_time")
        title = _FMS_PREFIX.sub("", sdefn.get("title") or "").strip() or skey
        try:
            conn = _conn(REG)
            try:
                with conn.cursor() as cur:
                    for chunk in _chunks(sorted(ids), 500):
                        ph = ",".join(["%s"] * len(chunk))
                        cur.execute(f"""SELECT `{tu_id}` AS sid, `{acol}` AS a,
                                               {f'`{fcol}`' if fcol else 'NULL'} AS fr,
                                               {f'`{tcol}`' if tcol else 'NULL'} AS tt,
                                               {f'`{acol_t}`' if acol_t else 'NULL'} AS at
                                          FROM {_qt(sdefn, 'task_updates')}
                                         WHERE `{tu_id}` IN ({ph}) AND `{acol}` IS NOT NULL
                                           AND TRIM(`{acol}`) NOT IN ('', '-', '--')
                                         {f'ORDER BY `{order}`' if order else ''}""", tuple(chunk))
                        latest, first = {}, {}
                        for r in cur.fetchall():
                            latest[int(r["sid"])] = r            # ordered: the last one wins
                            first.setdefault(int(r["sid"]), r)
                        for sid, r in first.items():
                            if str(r["fr"] or "").upper() == "START":    # the raise step's own file
                                for k in ids[sid]:
                                    lst = raised.setdefault(k, [])
                                    for p in fms_paths(r["a"]):
                                        if p not in lst:
                                            lst.append(p)
                        for sid, r in latest.items():
                            at = r["at"]
                            lbl = (f"{title} #{sid} · {r['fr'] or ''}{' → ' + str(r['tt']) if r['tt'] else ''}"
                                   + (f" · {at:%d-%b-%Y %H:%M}" if isinstance(at, datetime) else ""))
                            for k in ids[sid]:
                                out[k] = [{"path": p, "label": f"{lbl} · {str(p).split('/')[-1]}",
                                           "fms_key": skey} for p in fms_paths(r["a"])]
            finally:
                conn.close()
        except Exception:
            log.exception("source files %s failed", skey)
    return out, raised


def _raiser_files(defn, raise_row, raw):
    """The raiser's attachment(s): the raise row's file; else the
    'folder|a|b' column (tracker_config.attachment_base_url); else, for a
    task with NO raise row (old tasks migrated without their P1 update, e.g.
    New Task Creation before 02-Nov-2026), the tasks row's own attachment
    column, which the old code filled at raise."""
    files = fms_paths(_get(defn, "task_updates", raise_row, "attachment_path")) if raise_row else []
    files = files or fms_task_files(defn, raw)
    if not files and not raise_row and raw:
        col = _col(defn, "tasks", "attachment_path")
        files = fms_paths(raw.get(col)) if col else []
    return files


def _is_attachment_field(f):
    """A raise-form field that holds files: type 'file', or a text field whose
    key / tasks column is an attachment path (a hand-off's copied path)."""
    if f.get("type") == "file":
        return True
    names = f"{f.get('field_key') or ''} {f.get('task_column') or ''}".lower()
    return "attachment" in names


def _merge_files(first, more):
    """first + more, each stored file once (compared as fms_uploads/... keys)."""
    out, seen = [], set()
    for p in list(first or []) + list(more or []):
        k = fms_file_rel(p) or p
        if p and k not in seen:
            seen.add(k)
            out.append(p)
    return out


def fms_display_id(defn, task_id, values):
    """The Task ID a dashboard shows. Normally the task's own id; with
    tracker_config.display_source_id a task another FMS handed over (__source
    "<fms_key>#<id>") shows the SOURCE task's id instead, when that FMS writes
    to the same tasks table (one id sequence, so the number is unique):
    Estimation #379, handed over by PREPARATION OF BOQ #366, reads #366 /
    ESTI-366 (owner, 05-Nov-2026). Links and buttons keep the real id."""
    if (defn.get("tracker_config") or {}).get("display_source_id"):
        m = _SOURCE_RE.match(str((values or {}).get("__source") or "").strip())
        if m:
            src = fms_def(m.group(1))
            if src and src.get("task_db") == defn.get("task_db"):
                return m.group(2)
    return str(task_id)


def _dashboard_rows(defn, tasks, emp):
    ext = _task_extras(defn, [t["task_id"] for t in tasks])
    src_files, src_raised = _source_task_files(ext, [str(t["task_id"]) for t in tasks])
    xinfo = _xfms_info(defn, tasks, ext)
    # A consent tick is not a column: its "label" is a whole message.
    rf = [f for f in _raise_fields(defn) if f["type"] not in ("project", "consent")]
    # Only two attachment columns on every dashboard (owner, 05-Nov-2026):
    # Raiser Attachment and Solver Attachments. A raise-form file field (BOQ's
    # tg_attachment ...) or a text field holding a stored file path (the
    # "Raiser attachment" a hand-off copies) is not a column of its own; its
    # files are listed under Raiser Attachment instead.
    att_fields = [f for f in rf if _is_attachment_field(f)]
    rf = [f for f in rf if not _is_attachment_field(f)]
    tf = _type_field(defn)
    now = datetime.now()
    hol = fms_holidays()
    rows = []
    for t in tasks:
        key = str(t["task_id"])
        tdefn = _task_defn(defn, ext["versions"].get(key))
        step = tdefn["steps"].get(str(t["current_stage"] or "").strip())
        vals = ext["values"].get(key, {})
        raise_row, solver = _split_updates(tdefn, ext["updates"].get(key, []))
        # The LAST step doer's remark: what the latest submission wrote, not
        # an older step's when the latest has none (owner, 14-Nov-2026).
        solver_remark = str(_get(tdefn, "task_updates", solver[-1], "remark") or "").strip() if solver else ""
        # Who raised the task: the tasks row's creator, else the raise
        # update's submitter; the name is filled in below in one lookup.
        raiser_code = (_codes(t.get("created_by")) or [""])[0]
        if not raiser_code and raise_row:
            raiser_code = (_codes(_get(tdefn, "task_updates", raise_row, "submit_by")) or [""])[0]
        # Only the LAST doer's files: what the latest submission sent (from
        # BP5 to BP6, the BP6 doer sees just BP5's files), in every FMS
        # (owner, 13-Nov-2026). It used to list every step's files. A last
        # submission with no file shows none. A handed-over task none of whose
        # own steps has been submitted yet shows the handing task's latest
        # file (BOQ BP6 ...), which is that last doer's.
        # When the last submission uploaded NOTHING (a choice-only step like
        # WO P8 "Choose DEO"), go back to the most recent step that did and
        # say so: "P6 attachment — no attachment was given in P7, P8"
        # (owner, 18-Nov-2026: WO #353/#355/#356 at A1 showed no TI file).
        solver_files, seen_files, skipped = [], set(), []
        solver_note = ""
        for upd in reversed(solver):
            fr = str(_get(tdefn, "task_updates", upd, "from_stage", upd.get("from_stage")) or "").strip()
            paths = fms_paths(_get(tdefn, "task_updates", upd, "attachment_path"))
            if not paths:
                if fr and fr not in skipped:
                    skipped.append(fr)
                continue
            at = _get(tdefn, "task_updates", upd, "actual_time")
            to = _get(tdefn, "task_updates", upd, "to_stage", upd.get("to_stage")) or ""
            lbl = (f"{fr}{' → ' + str(to) if to else ''}"
                   + (f" · {at:%d-%b-%Y %H:%M}" if isinstance(at, datetime) else ""))
            if skipped:
                solver_note = (f"{fr or 'Earlier step'} attachment — no attachment was given in "
                               f"{', '.join(reversed(skipped))}")
            for p in paths:
                fkey = fms_file_rel(p) or p      # not `key`: that is the task's
                if fkey in seen_files:
                    continue
                seen_files.add(fkey)
                solver_files.append({"path": p, "label": f"{lbl} · {str(p).split('/')[-1]}"
                                     + (f" ({solver_note})" if solver_note else "")})
            break
        if not solver_files and src_files.get(key):
            # none of the task's own steps uploaded: the handing task's file
            solver_files = list(src_files.get(key, []))
            if skipped:
                solver_note = ("Handed-over task's attachment — no attachment was given in "
                               f"{', '.join(reversed(skipped))}")
        status = str(t["status"] or "")
        pending = status not in fms_done_statuses(tdefn)
        can_act = _can_act(tdefn, t, emp)
        pet = t["planned_end_time"]
        # "Why is it due then?" (tooltip on the deadline)
        dnote = fms_task_deadline_explain(tdefn, t, ext["updates"].get(key, []), vals, hol) \
            if pending and pet else ""
        rows.append({
            "deadline_note": dnote,
            "task": t,
            "display_id": fms_display_id(defn, t["task_id"], vals),
            "defn": tdefn,
            "step": step,
            "status": status,
            "pending": pending,
            # A Waiting task (parked until its parallel branches finish) has
            # no deadline of its own: never overdue, and no deadline shown.
            "overdue": bool(pending and status.lower() != "waiting"
                            and isinstance(pet, datetime) and pet < now),
            "hod_name": t.get("hod_name") or "",
            "from_stage": str(t.get("from_stage") or "").strip(),
            "raise_vals": {f["field_key"]: _field_display(f, vals.get(f["field_key"]), t["raw"])
                           for f in rf},
            "type_val": str(vals.get(tf["field_key"]) or (t["raw"].get(tf.get("task_column"))
                                                          if tf.get("task_column") else "") or "")
                        if tf else "",
            "raiser_code": raiser_code,
            "raiser_name": "",
            "raiser_remark": (_get(tdefn, "task_updates", raise_row, "remark") or "") if raise_row else "",
            # A handed-over task shows the SOURCE task's raise files (BOQ P1)
            # as its raiser's: its own first step only holds the file the
            # hand-off carried (BOQ BP6), which is listed in Solver Attachments.
            "raiser_files": _merge_files(
                src_raised.get(key) or _raiser_files(tdefn, raise_row, t["raw"]),
                [p for f in att_fields
                 for p in fms_paths(_field_display(f, vals.get(f["field_key"]), t["raw"]))]),
            "solver_remark": solver_remark,
            "solver_files": solver_files,
            "solver_note": solver_note,
            "can_act": can_act,
            "xfms": xinfo.get(key) or {},
            "options": fms_step_options(tdefn, step["step_code"]) if (can_act and step) else [],
            "fields": tdefn["forms"].get(int((step or {}).get("form_id") or 0), []) if can_act else [],
            "prefill": fms_step_prefill(tdefn["forms"].get(int((step or {}).get("form_id") or 0), []),
                                        t["raw"]) if can_act else {},
        })
    # Pending tasks first, then Waiting (parked until their parallel branches
    # finish), then the rest; each group keeps its order (newest first).
    # Owner, 05-Nov-2026.
    rank = {"pending": 0, "waiting": 1}
    rows.sort(key=lambda r: rank.get(str(r["status"] or "").strip().lower(), 2))
    _employee_names_in(rows, [f for f in rf if f["type"] == "employee"])
    try:
        rnames = _emp_names({str(r["raiser_code"]).strip().upper() for r in rows})
    except Exception:
        log.exception("raiser names for %s", defn.get("fms_key"))
        rnames = {}
    for r in rows:
        c = str(r["raiser_code"]).strip()
        r["raiser_name"] = rnames.get(c.upper()) or c
    panels = fms_extension_panels(defn, [r["task"] for r in rows if r["pending"] and r["can_act"]])
    for r in rows:
        r["ext_panel"] = panels.get(str(r["task"]["task_id"]))
    return rows, rf, tf


def _employee_names_in(rows, emp_fields):
    """An employee field (Name of Sender / Receiver ...) stores the code; the
    dashboard, its View modal and the Excel show the employee_master name
    instead (one lookup for all rows). A value that is not a known code
    (old imported rows hold names) is shown as it is."""
    if not emp_fields or not rows:
        return
    keys = [f["field_key"] for f in emp_fields]
    codes = {str(r["raise_vals"].get(k) or "").strip().upper() for r in rows for k in keys}
    try:
        names = _emp_names(codes)
    except Exception:
        current_app.logger.exception("employee names for %s", keys)
        return
    for r in rows:
        for k in keys:
            v = str(r["raise_vals"].get(k) or "").strip()
            if names.get(v.upper()):
                r["raise_vals"][k] = names[v.upper()]


def _status_badge(status):
    s = str(status or "").lower()
    return {"pending": "pending", "completed": "completed", "done": "completed",
            "cancelled": "cancelled", "canceled": "cancelled", "waiting": "waiting",
            "returned": "completed"}.get(s, "other")


def _common(defn, emp):
    return {"defn": defn, "can_raise": fms_can_raise(defn, emp),
            "can_cancel": fms_can_cancel(emp), "back_url": _back_url(),
            "can_bulk": fms_bulk_enabled(defn),
            "journey_base": _journey_url(defn), "status_badge": _status_badge,
            "can_edit_maps": fms_can_edit_maps(defn, emp),
            "can_view_maps": fms_can_view_maps(defn, emp),
            "ext_step_template": (fms_extension(defn) or {}).get("step_template"),
            "ext_raise_template": (fms_extension(defn) or {}).get("raise_template")}


# ── doer map editor (tracker_config.doer_maps) ───────────────────────────
#  The rows of a doer map's table with its code column(s) editable: the one
#  place the people of a 'map' doer rule are changed (New Task Creation's
#  Proposer / Doer per project + budget head + department).  Designers and
#  admins only.  Optional spec keys used here: "label" (the code column's
#  heading), "edited_by" (a column stamped with the editor's code) and
#  "on_edit" ({column: literal} written with every edit).

def fms_can_edit_maps(defn, emp):
    maps = (defn.get("tracker_config") or {}).get("doer_maps")
    return bool(maps) and (fms_is_designer(emp) or fms_is_admin(emp))


def fms_can_view_maps(defn, emp):
    """Who sees the Doer Map button and page: its editors (designers /
    admins), plus everyone who can open the FMS when
    tracker_config.doer_map_view_all is set (opt-in; read-only for them -
    New Task Creation, owner, 17-Nov-2026)."""
    tc = defn.get("tracker_config") or {}
    return fms_can_edit_maps(defn, emp) or (bool(tc.get("doer_maps")) and bool(tc.get("doer_map_view_all")))


def fms_map_tables(defn):
    """Pure: the doer maps that have a "key", grouped by table:
    [{"table", "key", "match": [cols], "codes": [(col, label, map)],
      "edited_by", "on_edit"}]."""
    out = {}
    for name, spec in ((defn.get("tracker_config") or {}).get("doer_maps") or {}).items():
        if not isinstance(spec, dict) or fms_doer_map_errors(spec) or not spec.get("key"):
            continue
        t = out.setdefault(spec["table"], {"table": spec["table"], "key": spec["key"], "match": [],
                                           "codes": [], "edited_by": None, "on_edit": {}})
        for c in spec["match"]:
            if c not in t["match"]:
                t["match"].append(c)
        if spec["code"] not in [c for c, _l, _n in t["codes"]]:
            t["codes"].append((spec["code"], str(spec.get("label") or name), name))
        if spec.get("backup") and spec["backup"] not in [c for c, _l, _n in t["codes"]]:
            t["codes"].append((spec["backup"], str(spec.get("backup_label") or "Backup"), name))
        if spec.get("edited_by") and _IDENT.match(str(spec["edited_by"])):
            t["edited_by"] = spec["edited_by"]
        for c, v in (spec.get("on_edit") or {}).items():
            if _IDENT.match(str(c)):
                t["on_edit"][c] = v
    return list(out.values())


def _active_codes(cur, codes):
    codes = sorted({str(c).strip().upper() for c in codes if c})
    if not codes:
        return set()
    cur.execute(f"""SELECT UPPER(TRIM(Emp_Code)) AS c FROM alcovedb_2024.employee_master
                     WHERE UPPER(TRIM(Emp_Code)) IN ({','.join(['%s'] * len(codes))})
                       AND UPPER(TRIM(COALESCE(STATUS, ''))) <> 'INACTIVE'""", tuple(codes))
    return {r["c"] for r in cur.fetchall()}


def _doer_map_save(defn, t, form, emp):
    """Apply one edit / add of the doer map editor.  Returns a message."""
    db, table = t["table"].split(".")
    vals = {c: (form.get(c) or "").strip().upper() or None for c, _l, _n in t["codes"]}
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            bad = {v for v in vals.values() if v} - _active_codes(cur, list(vals.values()))
            if bad:
                raise FmsError(f"Not an active employee code: {', '.join(sorted(bad))}.")
            sets = {**vals, **t["on_edit"]}
            if t["edited_by"]:
                sets[t["edited_by"]] = emp
            if form.get("action") == "add":
                keys = {c: (form.get("m_" + c) or "").strip() or None for c in t["match"]}
                if sum(1 for v in keys.values() if v) < len(keys) - 1:
                    raise FmsError("Fill the matching columns (only one may stay empty).")
                row = {**keys, **sets}
                cur.execute(f"INSERT INTO {_q(db, table)} ({', '.join(f'`{c}`' for c in row)}) "
                            f"VALUES ({', '.join(['%s'] * len(row))})", tuple(row.values()))
                msg = "Row added."
            else:
                rid = form.get("row_id")
                cur.execute(f"UPDATE {_q(db, table)} SET {', '.join(f'`{c}` = %s' for c in sets)} "
                            f"WHERE `{t['key']}` = %s", tuple(sets.values()) + (rid,))
                msg = f"Row {rid} saved."
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    fms_map_bust()
    _audit(defn, emp, "doer_map", {"table": t["table"], "row": form.get("row_id"),
                                  "values": vals, "action": form.get("action") or "edit"})
    return msg


@fms_bp.route("/<fms_key>/doer-map", methods=["GET", "POST"])
def doer_map(fms_key):
    if "emp_code" not in session:
        return _login_redirect()
    defn = _route_def(fms_key)
    emp = _emp()
    if not fms_can_view_maps(defn, emp):
        abort(403)
    tables = fms_map_tables(defn)
    if request.method == "POST":
        if not fms_can_edit_maps(defn, emp):     # view-only viewers never save
            abort(403)
        try:
            t = next((x for x in tables if x["table"] == request.form.get("table")), None)
            if not t:
                raise FmsError("Unknown map table.")
            flash(_doer_map_save(defn, t, request.form, emp), "success")
        except FmsError as e:
            flash(str(e), "danger")
        except Exception as e:
            current_app.logger.exception("doer map edit")
            flash(f"Could not save ({_errcode(e)}).", "danger")
        return redirect(url_for("fms_engine.doer_map", fms_key=fms_key))
    data = []
    for t in tables:
        db, table = t["table"].split(".")
        cols = [t["key"]] + t["match"] + [c for c, _l, _n in t["codes"]]
        names = ", ".join(f"alcovedb_2024.emp_name(`{c}`) AS `_n_{c}`" for c, _l, _n in t["codes"])
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute(f"SELECT {', '.join(f'`{c}`' for c in cols)}, {names} "
                            f"FROM {_q(db, table)} ORDER BY {', '.join(f'`{c}`' for c in t['match'])}")
                rows = cur.fetchall()
                every = {str(r.get(c) or "").strip().upper() for r in rows for c, _l, _n in t["codes"]} - {""}
                active = _active_codes(cur, every)
        finally:
            conn.close()
        data.append({**t, "rows": rows, "inactive": every - active})
    can_edit = fms_can_edit_maps(defn, emp)
    return render_template("fms_engine/doer_map.html", tables=data,
                           employees=active_employees_safe() if can_edit else [], **_common(defn, emp))


@fms_bp.route("/<fms_key>")
def dashboard(fms_key):
    if "emp_code" not in session:
        return _login_redirect()
    defn = _route_def(fms_key)
    emp = _emp()
    tasks = _list_tasks(defn, _visible_scope(defn, emp), emp)
    rows, raise_cols, type_field = _dashboard_rows(defn, tasks, emp)
    _hide = fms_dash_columns(defn)["hide"]
    raise_cols = [f for f in raise_cols if f["field_key"] not in _hide]
    any_emp = any(f["type"] == "employee" for r in rows for f in r["fields"])
    statuses = ["Pending"] + sorted({r["status"] for r in rows if r["status"] and r["status"] != "Pending"})
    stage_opts = [(c, defn["steps"][c].get("title") or "") for c in defn["order"]
                  if defn["steps"][c]["type"] not in ("start", "stop")
                  or fms_is_reentry_start(defn["steps"][c])]
    common = _common(defn, emp)
    import fms_menu_names
    part = fms_menu_names.view_of(defn["fms_key"], (request.args.get("view") or "").strip())
    if part:
        # one part of an FMS the System Team report lists as several (Purchase ->
        # Purchase / Rate Approval / PO to Delivery / Rectification / Cancellation):
        # tasks at those steps, or finished from one of them
        label, steps = part
        def _in_part(r):
            if steps is None:                     # a second name of the whole FMS
                return True
            t = r["task"]
            cur = str(t.get("current_stage") or "").strip()
            if cur in steps:
                return True
            return r["status"] in fms_done_statuses(defn) and str(t.get("from_stage") or "").strip() in steps
        rows = [r for r in rows if _in_part(r)]
        if steps is not None:
            stage_opts = [o for o in stage_opts if o[0] in steps]
        common["defn"] = dict(common["defn"], title=label)
    return render_template("fms_engine/dashboard.html", rows=rows, raise_cols=raise_cols,
                           type_field=type_field, statuses=statuses, stage_opts=stage_opts,
                           projects=_projects_safe(),
                           employees=active_employees_safe() if any_emp else [],
                           task_sheet=defn["fms_key"] in fms_task_sheet.TASK_SHEETS,
                           inline_view=fms_inline_view(defn),
                           dash_cols=fms_dash_columns(defn),
                           **common)


# Dashboards that show the View pop-up's fields as table columns (Status,
# HOD, Project and every raise-form field) - owner, 10-Nov-2026: Document
# Hand Over only. tracker_config.inline_view = true does the same for any FMS.
INLINE_VIEW_FMS = {"documents_handed_over"}


def fms_inline_view(defn):
    return (defn.get("fms_key") in INLINE_VIEW_FMS
            or bool((defn.get("tracker_config") or {}).get("inline_view")))


# Per-dashboard column choices (owner, 10-Nov-2026, Document Hand Over:
# "Remove name of Receiver, HOD and bring attachment front to left"):
#   hide      columns not shown - "__hod" (the HOD column) or a raise-form
#             field_key
#   att_left  Raiser / Solver Attachments right after Task ID
DASH_COLUMNS = {
    "documents_handed_over": {"hide": {"__hod", "receiver"}, "att_left": True},
}


def fms_dash_columns(defn):
    c = DASH_COLUMNS.get(defn.get("fms_key")) or {}
    return {"hide": set(c.get("hide") or ()), "att_left": bool(c.get("att_left"))}


@fms_bp.route("/<fms_key>/task/<int:task_id>/sheet.<fmt>")
def task_sheet(fms_key, task_id, fmt):
    """The View modal's download (fms_task_sheet.TASK_SHEETS: New Vendor /
    New Contractor Registration): one task as a "Field | Value" PDF or
    .xlsx. Only a task this user sees on the dashboard (same scope)."""
    if "emp_code" not in session:
        return _login_redirect()
    if fms_key not in fms_task_sheet.TASK_SHEETS or fmt not in ("pdf", "xlsx"):
        abort(404)
    defn = _route_def(fms_key)
    emp = _emp()
    found = _list_tasks(defn, _visible_scope(defn, emp), emp, limit=1, only_id=task_id)
    if not found:
        abort(404)
    raw = dict(found[0]["raw"])
    raw.setdefault("task_id", task_id)
    if fmt == "pdf":
        data, mt = fms_task_sheet.sheet_pdf(fms_key, raw), "application/pdf"
    else:
        data = fms_task_sheet.sheet_xlsx(fms_key, raw)
        mt = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return send_file(io.BytesIO(data), mimetype=mt, as_attachment=True,
                     download_name=fms_task_sheet.file_name(fms_key, raw, fmt), max_age=0)


def active_employees_safe():
    try:
        return active_employees()
    except Exception:
        current_app.logger.exception("employee list unreadable")
        return []


# History page: extra filters by a raise-form field (owner, 12-Nov-2026:
# "In Document Handed Over FMS History give a filter by Sender").
# fms_key -> [(field_key, label)]
HISTORY_FIELD_FILTERS = {
    "documents_handed_over": [("sender", "Sender")],
}


@fms_bp.route("/<fms_key>/history")
def history(fms_key):
    """Every move (task_updates) of the tasks this user can see."""
    if "emp_code" not in session:
        return _login_redirect()
    defn = _route_def(fms_key)
    emp = _emp()
    tasks = _list_tasks(defn, _visible_scope(defn, emp), emp, limit=3000)
    names = {str(t["task_id"]): t for t in tasks}
    ext = _task_extras(defn, [t["task_id"] for t in tasks])
    by_codes = set()
    moves = []
    for key, ups in ext["updates"].items():
        t = names.get(key)
        if not t:
            continue
        tdefn = _task_defn(defn, ext["versions"].get(key))
        for u in ups:
            frm = str(_get(tdefn, "task_updates", u, "from_stage", u.get("from_stage")) or "").strip()
            to = str(_get(tdefn, "task_updates", u, "to_stage") or "").strip()
            by = str(_get(tdefn, "task_updates", u, "submit_by") or "").strip().upper()
            if by:
                by_codes.add(by)
            moves.append({
                "task_id": t["task_id"], "task_name": t["task_name"], "project": t["project"],
                "from": frm, "to": to,
                "from_title": (tdefn["steps"].get(frm) or {}).get("title") or "",
                "to_title": (tdefn["steps"].get(to) or {}).get("title") or "",
                "decision": _get(tdefn, "task_updates", u, "decision") or "",
                "remark": _get(tdefn, "task_updates", u, "remark") or "",
                "files": fms_paths(_get(tdefn, "task_updates", u, "attachment_path"))
                         or (fms_task_files(tdefn, t["raw"]) if frm in _start_codes(tdefn) else []),
                "planned": _get(tdefn, "task_updates", u, "planned_end_time"),
                "actual": _get(tdefn, "task_updates", u, "actual_time"),
                "by": by,
                "late": bool(isinstance(_get(tdefn, "task_updates", u, "planned_end_time"), datetime)
                             and isinstance(_get(tdefn, "task_updates", u, "actual_time"), datetime)
                             and _get(tdefn, "task_updates", u, "actual_time")
                             > _get(tdefn, "task_updates", u, "planned_end_time")),
            })
    # raise-form fields shown as filters (HISTORY_FIELD_FILTERS); an
    # employee field holds a code, shown by name
    ffields = HISTORY_FIELD_FILTERS.get(defn.get("fms_key"), [])
    fvals = {}
    for key in names:
        vals = (ext.get("values") or {}).get(key) or {}
        fvals[key] = {fk: ("" if vals.get(fk) is None else
                           ", ".join(vals[fk]) if isinstance(vals.get(fk), list) else str(vals.get(fk)).strip())
                      for fk, _ in ffields}
        by_codes.update(v.upper() for v in fvals[key].values() if re.fullmatch(r"[A-Za-z]{2}\d{6}", v or ""))
    names_by = _emp_names(by_codes)
    for m in moves:
        m["by_name"] = names_by.get(m["by"]) or m["by"]
        m["fields"] = {fk: (names_by.get(v.upper()) or v) if v else ""
                       for fk, v in (fvals.get(str(m["task_id"])) or {}).items()}
    moves.sort(key=lambda m: (m["actual"] if isinstance(m["actual"], datetime) else datetime.min),
               reverse=True)
    field_filters = [{"key": fk, "label": lab,
                      "options": sorted({m["fields"].get(fk) for m in moves if m["fields"].get(fk)}, key=str.lower)}
                     for fk, lab in ffields]
    return render_template("fms_engine/history.html", moves=moves, field_filters=field_filters,
                           **_common(defn, emp))


def _emp_names(codes):
    codes = sorted(c for c in codes if c)
    if not codes:
        return {}
    out = {}
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            for chunk in _chunks(codes, 500):
                ph = ",".join(["%s"] * len(chunk))
                cur.execute(f"""SELECT UPPER(TRIM(Emp_Code)) AS c, Person_Accountable AS n
                                  FROM alcovedb_2024.employee_master
                                 WHERE UPPER(TRIM(Emp_Code)) IN ({ph})""", tuple(chunk))
                for r in cur.fetchall():
                    out[r["c"]] = r["n"]
    finally:
        conn.close()
    return out


# ── flowchart ────────────────────────────────────────────────────────────

FC_W, FC_H, FC_GX, FC_GY, FC_PAD = 200, 64, 60, 70, 30


def fms_flow_layout(defn):
    """Pure: boxes and arrows for the read-only flowchart.
    Nodes are layered by the first BFS distance from the start step(s);
    an edge to the same or an earlier layer is a 'back' edge, drawn as a
    curve on the right.  Returns {"nodes", "edges", "width", "height"}."""
    steps, order = defn["steps"], list(defn["order"])
    out_edges = {}
    for c in order:
        lst = [[e["to"], e.get("branch") or ""] for e in defn["edges"].get(c, [])
               if e["to"] in steps and not e.get("cond")]
        # Conditional arrows are drawn on their own (dashed, "if …" label).
        conds = [(e["to"], ((e.get("branch") or "") + " if " if e.get("branch") else "if ")
                  + fms_condition_summary(e["cond"]))
                 for e in defn["edges"].get(c, []) if e["to"] in steps and e.get("cond")]
        # Decision rows whose branch is not drawn as an edge: label an
        # unlabelled edge to the same step, else add the arrow.
        for d in steps[c].get("decisions") or []:
            to, lab = d.get("to_step"), str(d.get("label") or "")
            if to not in steps or any(t == to and b.lower() == lab.lower() for t, b in lst):
                continue
            blank = next((x for x in lst if x[0] == to and not x[1]), None)
            if blank:
                blank[1] = lab
            else:
                lst.append([to, lab])
        merged = {}                      # one arrow per target, labels joined
        for to, lab in lst:
            if to in merged:
                if lab and lab not in merged[to]:
                    merged[to].append(lab)
            else:
                merged[to] = [lab] if lab else []
        out_edges[c] = [(to, " / ".join(labs), False) for to, labs in merged.items()] \
            + [(to, lab, True) for to, lab in conds]
    starts = [c for c in order if steps[c]["type"] == "start"] or order[:1]
    level = {}
    queue = []
    for s in starts:
        level[s] = 0
        queue.append(s)
    while queue:
        c = queue.pop(0)
        for to, _b, _c in out_edges.get(c, []):
            if to not in level:
                level[to] = level[c] + 1
                queue.append(to)
    nxt = (max(level.values()) + 1) if level else 0
    for c in order:                       # unreachable steps go at the bottom
        if c not in level:
            level[c] = nxt
            nxt += 1
    rows = {}
    for c in order:
        rows.setdefault(level[c], []).append(c)
    max_cols = max((len(v) for v in rows.values()), default=1)
    width = FC_PAD * 2 + max_cols * FC_W + (max_cols - 1) * FC_GX + 160
    nodes = {}
    for lv, codes in rows.items():
        row_w = len(codes) * FC_W + (len(codes) - 1) * FC_GX
        x0 = FC_PAD + ((max_cols * FC_W + (max_cols - 1) * FC_GX) - row_w) / 2
        for i, c in enumerate(codes):
            st = steps[c]
            nodes[c] = {"code": c, "type": st["type"], "title": st.get("title") or "",
                        "x": x0 + i * (FC_W + FC_GX), "y": FC_PAD + lv * (FC_H + FC_GY),
                        "w": FC_W, "h": FC_H}
    height = FC_PAD * 2 + (max(rows) + 1 if rows else 1) * (FC_H + FC_GY)
    edges = []
    back_i = 0
    for c in order:
        for to, branch, is_cond in out_edges.get(c, []):
            a, b = nodes[c], nodes[to]
            back = level[to] <= level[c] or is_cond
            if back:
                back_i += 1
                off = 40 + 14 * back_i
                x1, y1 = a["x"] + a["w"], a["y"] + a["h"] / 2
                x2, y2 = b["x"] + b["w"], b["y"] + b["h"] / 2
                xr = max(x1, x2) + off
                path = f"M{x1:.0f},{y1:.0f} C{xr:.0f},{y1:.0f} {xr:.0f},{y2:.0f} {x2 + 4:.0f},{y2:.0f}"
                lx, ly = xr - 6, (y1 + y2) / 2
            else:
                x1, y1 = a["x"] + a["w"] / 2, a["y"] + a["h"]
                x2, y2 = b["x"] + b["w"] / 2, b["y"] - 4
                my = (y1 + y2) / 2
                path = f"M{x1:.0f},{y1:.0f} C{x1:.0f},{my:.0f} {x2:.0f},{my:.0f} {x2:.0f},{y2:.0f}"
                lx, ly = (x1 + x2) / 2 + 6, my
            low = branch.split(" / ")[0].lower()
            edges.append({"from": c, "to": to, "label": branch, "path": path, "back": back,
                          "lx": lx, "ly": ly, "cond": is_cond,
                          "kind": "yes" if low == "yes" else ("no" if low in ("no", "cancel") else "")})
    width = max(width, max((n["x"] + n["w"] for n in nodes.values()), default=0)
                + 60 + 14 * back_i + FC_PAD)
    return {"nodes": [nodes[c] for c in order], "edges": edges, "width": int(width),
            "height": int(height)}


@fms_bp.route("/<fms_key>/flowchart")
def flowchart(fms_key):
    if "emp_code" not in session:
        return _login_redirect()
    defn = _route_def(fms_key)
    if "fms_flowchart" in current_app.blueprints:   # the printed-style chart
        return redirect(url_for("fms_flowchart.chart", fms_key=defn["fms_key"],
                                view=(request.args.get("view") or None)))
    emp = _emp()
    return render_template("fms_engine/flowchart.html", flow=fms_flow_layout(defn),
                           steps=[defn["steps"][c] for c in defn["order"]], **_common(defn, emp))


@fms_bp.route("/<fms_key>/raise", methods=["GET", "POST"])
def raise_task(fms_key):
    if "emp_code" not in session:
        return _login_redirect()
    defn = _route_def(fms_key)
    emp = _emp()
    designer = fms_is_designer(emp)
    if not fms_can_raise(defn, emp):
        abort(403)
    fields = _raise_fields(defn, emp)
    if request.method == "POST":
        try:
            vals, files = _form_values(fields)
            att = _upload(fms_key, "attachment")
            if att:
                files["attachment"] = att
            tid = fms_raise(fms_key, request.form.get("task_name") or "",
                            (request.form.get("project") or "").strip(), vals, files, emp,
                            source="form" if fields else "manual",
                            remark=(request.form.get("remark") or "").strip(),
                            allow_draft=designer)
            flash(f"Task #{tid} raised.", "success")
            return redirect(url_for("fms_engine.dashboard", fms_key=fms_key))
        except FmsError as e:
            flash(str(e), "danger")
    projects = (defn.get("project_values") or []) + _projects_safe()
    choices = None
    try:
        choices = fms_raise_when_choices(defn, emp, fields, projects)
    except Exception:
        log.exception("raise_when_narrow %s", fms_key)   # the form still works, unnarrowed
    return render_template("fms_engine/raise.html", fields=fms_apply_raise_when_choices(fields, choices),
                           public=False, employees=_employees_if(fields), form=request.form,
                           projects=projects, raise_choices=choices, **_common(defn, emp))


@fms_bp.route("/<fms_key>/raise/prefill")
def raise_prefill(fms_key):
    """The raise form's live lookups (tracker_config.raise_prefill /
    raise_narrow) for the answers chosen so far (query: f_<key>, project)."""
    if "emp_code" not in session:
        return jsonify({"error": "login"}), 401
    defn = _route_def(fms_key)
    emp = _emp()
    if not fms_can_raise(defn, emp):
        abort(403)
    values = {k[2:]: v.strip() for k, v in request.args.items() if k.startswith("f_")}
    project = (request.args.get("project") or values.get("project") or "").strip()
    fixed = fms_fixed_project(defn)
    if fixed:
        project = fixed
    if not project:
        project = next((values.get(f["field_key"]) for f in _raise_fields(defn, emp)
                        if f.get("type") == "project" and values.get(f["field_key"])), "")
    try:
        if project:
            project = fms_task_project(project, fms_project_rows(),
                                       defn.get("project_values") or []) or project
        names = {}
        pre = fms_raise_prefill(defn, project, values)
        if any(pre.values()):
            try:
                names = {str(e.get("emp_code") or "").strip().upper(): e.get("name") or ""
                         for e in active_employees()}
            except Exception:
                names = {}
        return jsonify({
            "prefill": {k: ({"code": c, "name": names.get(c, "")} if c else None)
                        for k, c in pre.items()},
            "narrow": fms_raise_narrow(defn, project, values)})
    except Exception:
        current_app.logger.exception("raise prefill %s", fms_key)
        return jsonify({"prefill": {}, "narrow": {}, "error": "lookup failed"})


def _employees_if(fields):
    if any(f["type"] == "employee" for f in fields):
        try:
            return active_employees()
        except Exception:
            return []
    return []


def _projects_safe():
    try:
        return fms_projects()
    except Exception:
        current_app.logger.exception("fms_project unreadable")
        return []


# ── custom public page (tracker_config.public_page, opt-in) ─────────────
#  {"template": "public_vendor_registration.html",   (a file in templates/)
#   "inputs": {"<posted name>": "<field_key>" | {"field": key, "value": literal}},
#   "multi_separator": ", ",                          (default ",")
#   "done_message": "..."}
#  The page keeps its own design and input names; each raise field is read
#  from the names "inputs" maps onto it, then its own key, then f_<key>
#  (the first one posted wins). {"field", "value"} = a checkbox: posted at
#  all -> the literal. Success flashes done_message ('success') and
#  redirects back to the page (the template shows its thank-you state);
#  a refusal flashes 'danger' and shows the page again.

_TEMPLATE_NAME = re.compile(r"^[A-Za-z0-9_\-]+\.html$")


def fms_public_page(defn):
    """tracker_config.public_page when it names a plain template file, else None."""
    pp = (defn.get("tracker_config") or {}).get("public_page")
    if isinstance(pp, dict) and _TEMPLATE_NAME.match(str(pp.get("template") or "").strip()):
        return pp
    return None


def fms_public_input_names(fields, inputs):
    """Pure: ({field_key: [posted names to try, in order]}, {posted name: literal})."""
    mapped, literal = {}, {}
    for posted, spec in (inputs or {}).items():
        key = spec.get("field") if isinstance(spec, dict) else spec
        if not key:
            continue
        mapped.setdefault(str(key), []).append(str(posted))
        if isinstance(spec, dict) and "value" in spec:
            literal[str(posted)] = spec["value"]
    names = {}
    for f in fields or []:
        k = f["field_key"]
        seq = []
        for n in mapped.get(k, []) + [k, "f_" + k]:
            if n not in seq:
                seq.append(n)
        names[k] = seq
    return names, literal


def _public_form_values(fms_key, fields, pp):
    """Read a custom public page's answers (see fms_public_page)."""
    names, literal = fms_public_input_names(fields, pp.get("inputs"))
    sep = str(pp.get("multi_separator") or ",")
    vals, files = {}, {}
    for f in fields:
        k = f["field_key"]
        for n in names[k]:
            if f["type"] == "file":
                p = _upload(fms_key, n)
                if p:
                    files[k] = p
                    break
            elif f["type"] == "multiselect":
                got = [v.strip() for v in request.form.getlist(n) if v and v.strip()]
                if got:
                    vals[k] = sep.join(got)
                    break
            else:
                v = request.form.get(n)
                if v is not None and str(v).strip() != "":
                    vals[k] = str(literal.get(n, v)).strip()
                    break
    return vals, files


@fms_bp.route("/public/<fms_key>", methods=["GET", "POST"])
def public_raise(fms_key):
    defn = _route_def(fms_key)
    if "public" not in defn["raise_modes"] or defn["status"] != "published":
        abort(404)
    fields = _raise_fields(defn)
    pp = fms_public_page(defn)
    done = None
    if request.method == "POST":
        if request.form.get("website"):            # honeypot
            abort(400)
        try:
            vals, files = _public_form_values(fms_key, fields, pp) if pp else _form_values(fields)
            done = fms_raise(fms_key, "" if pp else (request.form.get("task_name") or ""),
                             (request.form.get("project") or "").strip(), vals, files,
                             "PUBLIC", source="public",
                             remark=(request.form.get("remark") or "").strip())
            if pp:
                flash(str(pp.get("done_message") or f"Thank you — your request is recorded as #{done}."),
                      "success")
                return redirect(request.path, code=303)
        except FmsError as e:
            flash(str(e), "danger")
    if pp:
        return render_template(pp["template"].strip(), defn=defn, fields=fields, public=True,
                               form=request.form, done=done)
    return render_template("fms_engine/raise.html", defn=defn, fields=fields, public=True,
                           employees=[], form=request.form, done=done,
                           projects=_projects_safe(), can_raise=False, can_cancel=False,
                           back_url="/", journey_base="", status_badge=_status_badge)


@fms_bp.route("/<fms_key>/task/<int:task_id>")
def task_detail(fms_key, task_id):
    """Kept for old links and mails: the task's own page (its journey lives
    on the central Task Journey page)."""
    if "emp_code" not in session:
        return _login_redirect()
    base = _route_def(fms_key)
    emp = _emp()
    conn = _conn(REG)
    try:
        with conn.cursor() as cur:
            ver = _task_version(cur, base, task_id)
            defn = base if ver in (None, base["version"]) else (fms_def(fms_key, ver) or base)
            task = _fetch_task(cur, defn, task_id, visible_only=False)
            if not task:
                abort(404)
            values = _task_values(cur, defn, task_id)
            order = _col(defn, "task_updates", "update_id") or _col(defn, "task_updates", "actual_time")
            sub = _col(defn, "task_updates", "submit_by")
            cur.execute(f"""SELECT u.*{f', alcovedb_2024.emp_name(u.`{sub}`) AS _by' if sub else ''}
                              FROM {_qt(defn, 'task_updates')} u WHERE u.`{_tu_key(defn)[0]}` = %s
                             {f'ORDER BY u.`{order}`' if order else ''}""", (task_id,))
            raw = cur.fetchall()
            doer_name = None
            if task["actual_doer"]:
                cur.execute("SELECT alcovedb_2024.emp_names(%s) AS n", (task["actual_doer"],))
                doer_name = (cur.fetchone() or {}).get("n")
    finally:
        conn.close()
    journey = []
    for u in raw:
        frm = str(_get(defn, "task_updates", u, "from_stage", u.get("from_stage")) or "")
        to = str(_get(defn, "task_updates", u, "to_stage") or "")
        journey.append({
            "from": frm, "to": to,
            "from_title": (defn["steps"].get(frm) or {}).get("title") or "",
            "to_title": (defn["steps"].get(to) or {}).get("title") or "",
            "decision": _get(defn, "task_updates", u, "decision"),
            "remark": _get(defn, "task_updates", u, "remark"),
            "attachment": _get(defn, "task_updates", u, "attachment_path")
                          or (",".join(fms_task_files(defn, task["raw"]))
                              if frm in _start_codes(defn) else None),
            "planned": _get(defn, "task_updates", u, "planned_end_time"),
            "actual": _get(defn, "task_updates", u, "actual_time"),
            "by": u.get("_by") or _get(defn, "task_updates", u, "submit_by"),
        })
    code = str(task["current_stage"] or "").strip()
    step = defn["steps"].get(code)
    if step is None and fms_scope_codes(base) is not None:
        # A row of another definition on the same schema (stage_scope):
        # show it on that FMS's page.
        owner = fms_def_for_stage(base["task_db"], code)
        if owner and owner["fms_key"] != base["fms_key"]:
            return redirect(url_for("fms_engine.task_detail", fms_key=owner["fms_key"],
                                    task_id=task_id))
    designer = fms_is_designer(emp)
    allowed = set(_codes(task["actual_doer"])) | set(_codes(task["pool"]))
    vis = _col(defn, "tasks", "is_view")
    hidden = bool(vis and str(task["raw"].get(vis)) == "0")
    can_act = (not hidden) and _can_act(defn, task, emp)
    if not (emp in allowed or fms_can_view_all(defn, emp)
            or str(task.get("created_by") or "").strip().upper() == emp):
        abort(403)
    step_fields = defn["forms"].get(int((step or {}).get("form_id") or 0), [])
    try:
        xfms = _xfms_info(defn, [task], _task_extras(defn, [task_id])).get(str(task_id)) or {}
    except Exception:
        current_app.logger.exception("cross-FMS info #%s", task_id)
        xfms = {}
    ext_panel = fms_extension_panels(defn, [task]).get(str(task_id)) if can_act else None
    return render_template("fms_engine/task.html", task=task, step=step, xfms=xfms,
                           ext_panel=ext_panel,
                           display_id=fms_display_id(defn, task["task_id"], values),
                           journey=journey, values={k: v for k, v in values.items()
                                                    if not k.startswith("__")},
                           options=fms_step_options(defn, code) if step else [],
                           fields=step_fields, can_act=can_act, designer=designer,
                           prefill=fms_step_prefill(step_fields, task["raw"]),
                           hidden=hidden, doer_name=doer_name,
                           deadline_note=fms_task_deadline_explain(defn, task, raw, values),
                           employees=_employees_if(step_fields), projects=_projects_safe(),
                           **{**_common(base, emp), "defn": defn,
                              "journey_base": _journey_url(defn, task_id)})


@fms_bp.route("/<fms_key>/submit/<int:task_id>", methods=["POST"])
def submit(fms_key, task_id):
    if "emp_code" not in session:
        return _login_redirect()
    base = _route_def(fms_key)
    back = request.form.get("next") == "task"
    try:
        # The form fields of the step on the version this task runs on.
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                ver = _task_version(cur, base, task_id)
        finally:
            conn.close()
        defn = _task_defn(base, ver)
        step = defn["steps"].get((request.form.get("stage") or "").strip()) or {}
        fields = defn["forms"].get(int(step.get("form_id") or 0), [])
        vals, files = _form_values(fields)
        att = _upload(fms_key, "attachment")
        if att:
            files["attachment"] = att
        res = fms_submit(fms_key, task_id, request.form.get("decision") or None,
                         request.form.get("remark") or "", vals, files, _emp(),
                         expected_stage=request.form.get("stage") or None)
        flash(res["message"] + ("" if not res["notes"] else " " + "; ".join(res["notes"])),
              "success")
        return redirect(url_for("fms_engine.dashboard", fms_key=fms_key))
    except FmsError as e:
        flash(f"Task #{task_id}: {e}", "danger")
    if back:
        return redirect(url_for("fms_engine.task_detail", fms_key=fms_key, task_id=task_id))
    return redirect(url_for("fms_engine.dashboard", fms_key=fms_key))


@fms_bp.route("/<fms_key>/bulk", methods=["GET", "POST"])
def bulk(fms_key):
    """One step for many tasks (tracker_config.bulk_submit): pick a step,
    tick the tasks of it you may act on, fill the step's form once."""
    if "emp_code" not in session:
        return _login_redirect()
    defn = _route_def(fms_key)
    if not fms_bulk_enabled(defn):
        abort(404)
    emp = _emp()
    if request.method == "POST":
        stage = (request.form.get("stage") or "").strip()
        ids = [x for v in request.form.getlist("task_ids") for x in str(v).split(",") if x.strip()]
        try:
            if not ids:
                raise FmsError("Tick at least one task.")
            step = defn["steps"].get(stage) or {}
            fields = defn["forms"].get(int(step.get("form_id") or 0), [])
            vals, files = _form_values(fields)
            att = _upload(fms_key, "attachment")
            if att:
                files["attachment"] = att
            res = fms_bulk_submit(fms_key, ids, request.form.get("decision") or None,
                                  request.form.get("remark") or "", vals, files, emp,
                                  expected_stage=stage or None)
            if res["done"]:
                flash(f"{len(res['done'])} task(s) submitted at {stage}.", "success")
            if res["failed"]:
                flash(f"{len(res['failed'])} task(s) not submitted: "
                      + "; ".join(f"#{t}: {m}" for t, m in res["failed"][:10])
                      + (" ..." if len(res["failed"]) > 10 else ""), "danger")
        except FmsError as e:
            flash(str(e), "danger")
        return redirect(url_for("fms_engine.bulk", fms_key=fms_key, stage=stage or None))
    tasks = [t for t in _list_tasks(defn, "pending", emp, limit=5000) if _can_act(defn, t, emp)]
    counts = {}
    for t in tasks:
        c = str(t["current_stage"] or "").strip()
        counts[c] = counts.get(c, 0) + 1
    stage_opts = [(c, defn["steps"][c].get("title") or "", counts[c])
                  for c in defn["order"] if c in counts]
    stage = (request.args.get("stage") or "").strip()
    if stage not in counts:
        stage = stage_opts[0][0] if stage_opts else ""
    step = defn["steps"].get(stage)
    rows = sorted((t for t in tasks if str(t["current_stage"] or "").strip() == stage),
                  key=lambda t: t["task_id"])
    cols = [f for f in _raise_fields(defn) if f.get("task_column") and f["type"] != "project"][:8]
    filters = fms_bulk_filters(defn)
    for t in rows:
        t["cols"] = [t["raw"].get(f["task_column"]) for f in cols]
        t["filters"] = ["" if t["raw"].get(f["column"]) is None else str(t["raw"].get(f["column"]))
                        for f in filters]
    fields = defn["forms"].get(int((step or {}).get("form_id") or 0), []) if step else []
    return render_template("fms_engine/bulk.html", rows=rows, cols=cols, stage=stage, step=step,
                           filters=filters,
                           stage_opts=stage_opts, fields=fields,
                           options=fms_step_options(defn, stage) if step else [],
                           employees=_employees_if(fields), projects=_projects_safe(),
                           **_common(defn, emp))


@fms_bp.route("/<fms_key>/cancel/<int:task_id>", methods=["POST"])
def cancel(fms_key, task_id):
    if "emp_code" not in session:
        return _login_redirect()
    _route_def(fms_key)
    if not fms_can_cancel(_emp()):
        abort(403)
    remark = (request.form.get("remark") or "").strip()
    try:
        att = _upload(fms_key, "attachment")
        if not remark or not att:
            raise FmsError("A remark and an attachment are required to cancel.")
        ok = fms_cancel(fms_key, task_id, remark, att, _emp())
        flash(f"Task #{task_id} cancelled." if ok else f"Task #{task_id} was not open.",
              "success" if ok else "warning")
    except FmsError as e:
        flash(f"Task #{task_id}: {e}", "danger")
    return redirect(url_for("fms_engine.dashboard", fms_key=fms_key))


@fms_bp.route("/<fms_key>/schedule/<int:schedule_id>/fire", methods=["POST"])
def schedule_fire(fms_key, schedule_id):
    """Admin / designer catch-up: raise one slot of a schedule now
    (fms_schedule_fire; form fields slot = YYYY-MM-DD, force = 1)."""
    if "emp_code" not in session:
        return _login_redirect()
    defn = _route_def(fms_key)
    emp = _emp()
    if not (fms_is_admin(emp) or fms_is_designer(emp)):
        abort(403)
    try:
        conn = _conn(REG)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT fms_id FROM alcovedb_2024.fms_schedule WHERE schedule_id = %s",
                            (schedule_id,))
                row = cur.fetchone()
        finally:
            conn.close()
        if not row or int(row["fms_id"]) != int(defn.get("fms_id") or 0):
            raise FmsError(f"Schedule #{schedule_id} is not a schedule of {defn['title']}.")
        res = fms_schedule_fire(schedule_id, request.form.get("slot"), emp,
                                force=request.form.get("force") == "1")
        flash(res["message"], "success" if res["ok"] else "warning")
    except FmsError as e:
        flash(str(e), "danger")
    back = request.form.get("next") or request.referrer
    return redirect(back if back and back.startswith("/") else
                    url_for("fms_engine.dashboard", fms_key=fms_key))


@fms_bp.route("/<fms_key>/export")
def export(fms_key):
    """Excel of the tasks this user sees on the dashboard, with the same
    columns (raise-form answers included)."""
    if "emp_code" not in session:
        return _login_redirect()
    defn = _route_def(fms_key)
    emp = _emp()
    tasks = _list_tasks(defn, _visible_scope(defn, emp), emp, limit=50000)
    rows, raise_cols, _tf = _dashboard_rows(defn, tasks, emp)
    # The dashboard's filters (sent by its Export link), matched the same way
    # its applyFilters() does - so the file holds the rows on screen.
    a = request.args
    low = lambda v: str(v or "").strip().lower()  # noqa: E731
    q, f_stage, f_status, f_proj, f_type = (low(a.get(k)) for k in ("q", "stage", "status", "project", "type"))
    rows = [r for r in rows
            if (not q or q in low(r["task"]["task_name"]) or q in "#" + str(r["display_id"]))
            and (not f_stage or low(r["task"]["current_stage"]) == f_stage)
            and (not f_status or low(r["status"]) == f_status)
            and (not f_proj or low(r["task"]["project"]) == f_proj)
            and (not f_type or low(r["type_val"]) == f_type)]
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    # Excel refuses / \ ? * [ ] : in a sheet name ("WO New/Amendment ...")
    ws.title = (re.sub(r"[/\\?*\[\]:]", "-", defn["title"] or "") or "FMS")[:31]
    head = (["Task ID", "Task", "HOD", "From stage", "Current stage", "Step task", "Status",
             "Project"] + [f.get("label") or f["field_key"] for f in raise_cols]
            + ["Raiser remark", "Raiser attachment", "Doer", "Doer code", "Planned end",
               "Original deadline", "Created", "Overdue", "Solver remarks", "Solver attachments"])
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True)

    def files_txt(paths):
        return ", ".join(p if isinstance(p, str) else p.get("path", "") for p in paths)

    def clean(v):
        # a control character in a remark makes openpyxl refuse the whole file
        return ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v

    for r in rows:
        t = r["task"]
        rv = [files_txt(r["raise_vals"][f["field_key"]]) if f["type"] == "file"
              else r["raise_vals"][f["field_key"]] for f in raise_cols]
        ws.append([clean(v) for v in [r["display_id"], t["task_name"], r["hod_name"], r["from_stage"],
                   t["current_stage"], t["step_title"], r["status"], t["project"]] + rv
                  + [r["raiser_remark"], files_txt(r["raiser_files"]), t["doer_name"],
                     t["actual_doer"], t["planned_end_time"], t["first_planned_end_time"],
                     t["created_at"], "Yes" if r["overdue"] else "", r["solver_remark"],
                     (f"[{r['solver_note']}] " if r.get("solver_note") else "")
                     + files_txt(r["solver_files"])]])
    for i, h in enumerate(head, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(10, min(40, len(str(h)) + 6))
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f"{fms_key}_{datetime.now():%Y%m%d_%H%M}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ══════════════════════════════════════════════════════════════════════════
#  WIRING
# ══════════════════════════════════════════════════════════════════════════

_SCHED = {"started": False}


_WARMER = {"started": False}


def _start_def_warmer(app):
    """Load every published definition in the background shortly after the
    process starts, then every DEF_STALE_MAX / 2, so no request - least of
    all the first dashboard after a deploy - builds them itself (see DEF_TTL).
    FMS_DEF_WARMER=0 turns it off."""
    if _WARMER["started"] or os.environ.get("FMS_DEF_WARMER", "1") == "0":
        return
    _WARMER["started"] = True

    def run():
        _time.sleep(5)
        while True:
            try:
                with app.app_context():
                    for r in fms_list_definitions():
                        if r.get("status") == "published":
                            # cached ones are only checked (_def_refresh), not reloaded
                            key = (str(r["fms_key"]).lower(), None)
                            try:
                                _def_refresh(key)
                            except Exception as exc:
                                log.warning("warm %s failed (%s)", r["fms_key"], _errcode(exc))
            except Exception:
                log.exception("definition warmer pass failed")
            _time.sleep(DEF_STALE_MAX / 2)

    threading.Thread(target=run, name="fms-def-warmer", daemon=True).start()


def fms_engine_init(app, claim=None, scheduler=True):
    """Register the blueprint and (unless scheduler=False or
    FMS_ENGINE_SCHEDULER=0) the every-minute schedule tick.  Safe to call
    once per process. APP.py passes scheduler=False: scheduled raising runs
    only from tasks-creation.py."""
    if "fms_engine" not in app.blueprints:
        app.register_blueprint(fms_bp)
    _start_def_warmer(app)
    if (not scheduler or _SCHED["started"]
            or os.environ.get("FMS_ENGINE_SCHEDULER", "1") == "0"):
        return
    from apscheduler.schedulers.background import BackgroundScheduler

    def job():
        with app.app_context():
            try:
                fms_schedule_tick(claim=claim)
            except Exception:
                log.exception("fms_schedule_tick failed")

    sched = BackgroundScheduler(timezone="Asia/Kolkata")
    sched.add_job(job, "interval", minutes=1, id="fms_engine_schedule_tick",
                  replace_existing=True, coalesce=True, max_instances=1)
    sched.start()
    _SCHED["started"] = True
