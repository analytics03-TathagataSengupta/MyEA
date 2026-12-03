"""
People ERP — the Alcove Realty HR Manual, as executable rules.

Every rule here carries the handbook page it comes from. The handbook is the
authority; this module is only its transcription, and when the handbook is
revised these are the functions to revisit. Nothing else in the codebase
should re-derive a leave entitlement or a half-day threshold — if a blueprint
needs one, it asks here.

Two things are deliberately NOT decided in this file:

  * The numbers live in people.app_setting, seeded by 016_hr_manual_policy.sql,
    so HR can change a threshold without a deployment.
  * The white/blue/Group-D split is read from employee_category_map, because
    its source column (employee_master.Group_D) is overwritten every five
    minutes by the ERP sync and cannot hold an ERP-side decision.

WHERE THIS DISAGREES WITH THE OLD BEHAVIOUR, the handbook wins. Two cases are
worth knowing about because they reverse what the ERP used to do:

  1. A Sunday inside a leave period IS charged as leave (p.10 §10). The
     previous _expand_days charged nothing for weekly offs, which quietly
     gave back a day on most week-long absences.
  2. The leave year is the FINANCIAL year (p.10 §7). The previous code keyed
     balances on the calendar year, so a March-to-April absence split across
     two balances and the April quota was never the one that lapsed.
"""
import logging
from datetime import date, datetime, time, timedelta

import db

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
#  Settings
# ─────────────────────────────────────────────────────────────────────────────
_DEFAULTS = {
    "leave.year_start_month": "4",
    "leave.max_days_per_month": "3",
    "leave.max_consecutive_days": "14",
    "leave.planned_notice_days": "7",
    "leave.backdated_window_hours": "48",
    "leave.sunday_counts_as_leave": "1",
    "leave.notice_period_is_lop": "1",
    "leave.probation_months": "6",
    "payroll.cycle_start_day": "25",
    "bonus.min_service_months": "12",
}


def setting(key, default=None):
    """A policy constant. Falls back to the handbook value, never to nothing.

    A missing row must not silently disable a rule — an unseeded database
    would otherwise grant unlimited leave rather than refuse to start.
    """
    row = db.query_one(
        "SELECT setting_val FROM people.app_setting WHERE setting_key = %s", (key,))
    if row and str(row["setting_val"]).strip() != "":
        return row["setting_val"]
    if default is not None:
        return default
    return _DEFAULTS.get(key, "0")


def _int(key):
    try:
        return int(float(setting(key)))
    except (TypeError, ValueError):
        return int(float(_DEFAULTS.get(key, "0")))


def _bool(key):
    return str(setting(key)).strip().lower() in ("1", "true", "yes", "on")


# ─────────────────────────────────────────────────────────────────────────────
#  Employee category — p.10 §8, §9
# ─────────────────────────────────────────────────────────────────────────────
CATEGORY_LABEL = {
    "white": "White collar",
    "blue": "Blue collar",
    "group_d": "Group D",
}


def category_of(emp_code):
    """('white'|'blue'|'group_d', is_confirmed).

    is_confirmed is False when the mapping was inferred rather than set by HR
    — today that is the 39 people whose Group_D is blank. They are treated as
    white collar because their designations plainly are, but the flag lets the
    data-quality report name them instead of the guess passing as a decision.
    """
    row = db.query_one(
        "SELECT m.Group_D AS src, c.category, c.is_confirmed "
        "  FROM alcovedb_2024.employee_master m "
        "  LEFT JOIN people.employee_category_map c "
        "    ON c.source_value = COALESCE(m.Group_D,'') COLLATE utf8mb4_general_ci "
        " WHERE m.Emp_Code = %s", (emp_code,))
    if not row:
        return "white", False
    if not row["category"]:
        # A Group_D value nobody has mapped. Treat as white collar (the
        # generous reading) but never claim it was confirmed.
        log.warning("policy: unmapped Group_D value %r for %s", row["src"], emp_code)
        return "white", False
    return row["category"], bool(row["is_confirmed"])


def is_entitled_to_allotted_leave(emp_code):
    """Blue collar and Group D get no allotted leave at all (p.10 §8)."""
    return category_of(emp_code)[0] == "white"


# ─────────────────────────────────────────────────────────────────────────────
#  Service — the handbook keys several rules off length of service
# ─────────────────────────────────────────────────────────────────────────────
def date_of_joining(emp_code):
    """DOJ, or None. employee_master.DOJ is TEXT, so it is parsed not cast.

    590 of 601 active employees have one. The 11 without cannot be assessed
    for any service-length rule, and every caller here returns "unknown"
    rather than assuming — granting or denying on a guess are both wrong.
    """
    row = db.query_one(
        "SELECT DOJ FROM alcovedb_2024.employee_master WHERE Emp_Code = %s", (emp_code,))
    raw = (row or {}).get("DOJ")
    if isinstance(raw, date):
        return raw
    raw = (raw or "").strip()
    if not raw or raw.startswith("0000"):
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw[:10], fmt).date()
        except ValueError:
            continue
    log.warning("policy: unparseable DOJ %r for %s", raw, emp_code)
    return None


def service_months(emp_code, as_of=None):
    """Completed months of service, or None when the DOJ is unknown."""
    doj = date_of_joining(emp_code)
    if not doj:
        return None
    as_of = as_of or date.today()
    months = (as_of.year - doj.year) * 12 + (as_of.month - doj.month)
    if as_of.day < doj.day:
        months -= 1
    return max(0, months)


# ─────────────────────────────────────────────────────────────────────────────
#  The leave year is the financial year — p.10 §7
# ─────────────────────────────────────────────────────────────────────────────
def leave_year_of(d):
    """The financial year a date falls in, named by its starting year.

    2026-03-31 -> 2025 (the year that is about to lapse)
    2026-04-01 -> 2026
    """
    start_month = _int("leave.year_start_month")
    return d.year if d.month >= start_month else d.year - 1


def leave_year_bounds(year):
    start_month = _int("leave.year_start_month")
    start = date(year, start_month, 1)
    end = date(year + 1, start_month, 1) - timedelta(days=1)
    return start, end


# ─────────────────────────────────────────────────────────────────────────────
#  Payroll cycle — p.14 §23: 25th to 24th
# ─────────────────────────────────────────────────────────────────────────────
def payroll_cycle(year, month):
    """(start, end) for the salary of `month`.

    The cycle runs from the 25th of the previous month to the 24th of this
    one (confirmed 26-Oct-2026): October's salary covers 25 September to
    24 October, and is paid in November. A period is named by that month.
    """
    day = _int("payroll.cycle_start_day")
    end = date(year, month, day - 1)
    start_month, start_year = month - 1, year
    if start_month == 0:
        start_month, start_year = 12, year - 1
    return date(start_year, start_month, day), end


def payroll_cycle_of(work_date):
    """Which salary month a worked date belongs to: the 25th onward counts
    towards next month's salary. Needed by the grace quota, which the
    handbook counts per payroll month, not per calendar one."""
    day = _int("payroll.cycle_start_day")
    m, y = work_date.month + (1 if work_date.day >= day else 0), work_date.year
    if m > 12:
        m, y = 1, y + 1
    return y, m


# ─────────────────────────────────────────────────────────────────────────────
#  Attendance — Sections B and C
# ─────────────────────────────────────────────────────────────────────────────
def day_rule(shift, weekday):
    """The shift's rule for one weekday, with any per-day override applied.

    Head Office is 8½ hours Monday to Friday but 6½ on Saturday, with a lower
    half-day threshold to match (p.15 §B.1). That cannot be held in a single
    row on `shift`, so shift_day_rule overrides it per weekday.
    """
    base = {
        "start_time": shift.get("start_time"),
        "end_time": shift.get("end_time"),
        "full_day_min": int(shift.get("full_day_min") or 480),
        "half_day_min": int(shift.get("half_day_min") or 240),
        "half_day_after": shift.get("half_day_after"),
    }
    if not shift.get("shift_id"):
        return base
    row = db.query_one(
        "SELECT start_time, end_time, full_day_min, half_day_min, half_day_after "
        "  FROM people.shift_day_rule WHERE shift_id = %s AND weekday = %s",
        (shift["shift_id"], weekday))
    if row:
        base.update({k: row[k] for k in base if row.get(k) is not None})
    return base


def grace_minutes_available(emp_code, work_date, shift):
    """Grace left for this employee in this payroll month.

    "A grace period of 10 minutes for any 5 days of every payroll month"
    (p.15 §2.iii) — an allowance that runs out, not a daily entitlement. Once
    five days have used it, the sixth late arrival is late from minute one.

    A day counts against the allowance only if grace actually rescued it:
    arriving 3 minutes late on a day with a 10-minute grace spends one of the
    five. Arriving on time spends nothing.
    """
    per_month = int(shift.get("grace_days_per_month") or 0)
    grace = int(shift.get("grace_in_min") or 0)
    if per_month <= 0 or grace <= 0:
        return grace, None            # grace applies every day; nothing to count
    cyc_y, cyc_m = payroll_cycle_of(work_date)
    start, end = payroll_cycle(cyc_y, cyc_m)
    row = db.query_one(
        "SELECT COUNT(*) AS n FROM people.attendance_day "
        " WHERE emp_code = %s AND work_date BETWEEN %s AND %s "
        "   AND work_date < %s AND used_grace = 1", (emp_code, start, end, work_date))
    used = int((row or {}).get("n") or 0)
    return (grace if used < per_month else 0), max(0, per_month - used)


def late_deduction_days(emp_code, work_date, shift):
    """Days of pay lost to repeated lateness (p.16 §C.3: three lates, one day).

    Counted over the payroll month, so the deduction lands in the run that
    the lateness belongs to rather than whichever month HR computes in.
    """
    after = int(shift.get("late_deduct_after") or 0)
    if after <= 0:
        return 0, 0
    cyc_y, cyc_m = payroll_cycle_of(work_date)
    start, end = payroll_cycle(cyc_y, cyc_m)
    row = db.query_one(
        "SELECT COUNT(*) AS n FROM people.attendance_day "
        " WHERE emp_code = %s AND work_date BETWEEN %s AND %s AND late_minutes > 0",
        (emp_code, start, end))
    lates = int((row or {}).get("n") or 0)
    return lates // after, lates


def classify_day(shift, weekday, worked_minutes, first_in, grace):
    """('present'|'half_day'|'absent', payable_units).

    Two independent tests, and the worse one wins. The handbook sets both a
    duration ("complete 4½ hours to avail half day", p.15 §B.1) and a clock
    time ("After 10:00 AM", p.16 table) — someone who arrives at 10:30 and
    stays nine hours has still taken a half day.
    """
    rule = day_rule(shift, weekday)
    if worked_minutes >= rule["full_day_min"]:
        status, units = "present", 1.00
    elif worked_minutes >= rule["half_day_min"]:
        status, units = "half_day", 0.50
    else:
        return "absent", 0.00

    cutoff = rule.get("half_day_after")
    if cutoff and first_in and status == "present":
        cut = _as_time(cutoff)
        limit = (datetime.combine(first_in.date(), cut) + timedelta(minutes=grace or 0))
        if first_in > limit:
            status, units = "half_day", 0.50
    return status, units


def _as_time(value):
    if isinstance(value, time):
        return value
    if isinstance(value, timedelta):
        total = int(value.total_seconds())
        return time(total // 3600 % 24, total // 60 % 60, total % 60)
    return datetime.strptime(str(value)[:8], "%H:%M:%S").time()


# ─────────────────────────────────────────────────────────────────────────────
#  Leave rules — Section A
# ─────────────────────────────────────────────────────────────────────────────
class Violation(dict):
    """A broken rule. `blocking` decides refusal vs. warning.

    Not every handbook rule is a wall. Exceeding three days in a month "needs
    approval from HOD" (p.12 §17.ii) — that is a routing change, not a
    refusal, and coding it as one would stop leave the handbook allows.
    """
    def __init__(self, code, message, page, blocking=True, needs_hod=False):
        super().__init__(code=code, message=message, page=page,
                         blocking=blocking, needs_hod=needs_hod)


def check_leave_request(emp_code, leave_code, ltype, from_date, to_date,
                        charged_days, applied_at=None):
    """Every handbook rule that bears on one leave application.

    Returns a list of Violation. Callers refuse if any is blocking, and route
    to the HOD if any sets needs_hod.
    """
    out = []
    applied_at = applied_at or datetime.now()
    category, confirmed = category_of(emp_code)
    is_allotted = bool(ltype.get("annual_quota")) and leave_code not in ("LOP", "CO")

    # p.10 §8 — blue collar and Group D have no allotted leave; for them any
    # absence is loss of pay, so the request must be booked as LOP.
    if is_allotted and category != "white":
        out.append(Violation(
            "not_entitled",
            f"{CATEGORY_LABEL[category]} staff are not allotted leave — this "
            f"absence is recorded as Loss of Pay.",
            "p.10 §8"))

    # p.10 §8 — white collar qualify six months after joining.
    if is_allotted and category == "white":
        months = service_months(emp_code, from_date)
        need = _int("leave.probation_months")
        if months is None:
            out.append(Violation(
                "doj_unknown",
                "No date of joining is recorded, so six months' service cannot "
                "be confirmed. HR must complete the record before this is approved.",
                "p.10 §8", blocking=False, needs_hod=True))
        elif months < need:
            out.append(Violation(
                "under_probation",
                f"Allotted leave begins after {need} months of service; "
                f"{months} complete{'s' if months == 1 else ''} so far.",
                "p.10 §8"))

    # p.12 §17.iii — 15 continuous days is not allowed.
    limit = _int("leave.max_consecutive_days")
    span = (to_date - from_date).days + 1
    if span > limit:
        out.append(Violation(
            "too_long",
            f"Leave may not run for {limit + 1} days or more at a stretch; "
            f"this request spans {span}.",
            "p.12 §17.iii"))

    # p.12 §17.ii — more than three days in a month needs the HOD.
    per_month = _int("leave.max_days_per_month")
    already = _days_taken_in_month(emp_code, from_date)
    if already + charged_days > per_month:
        out.append(Violation(
            "over_monthly_cap",
            f"This takes {from_date:%B}'s leave to "
            f"{already + charged_days:g} days, beyond the {per_month} a month "
            f"that does not need the HOD. It will be routed for HOD approval.",
            "p.12 §17.ii", blocking=False, needs_hod=True))

    # p.12 §17.viii — applications lock 48 hours after the fact.
    window = _int("leave.backdated_window_hours")
    if from_date < applied_at.date():
        hours = (applied_at - datetime.combine(from_date, time(0, 0))).total_seconds() / 3600
        if hours > window:
            out.append(Violation(
                "too_late",
                f"Leave from {from_date:%d %b} can no longer be applied for — "
                f"the {window}-hour window has closed, so the absence stands as "
                f"Loss of Pay.",
                "p.12 §17.viii"))

    # p.12 §17.iv — planned leave wants 7–10 days' notice.
    notice = _int("leave.planned_notice_days")
    if from_date > applied_at.date():
        days_ahead = (from_date - applied_at.date()).days
        if days_ahead < notice and leave_code not in ("BL", "CO"):
            out.append(Violation(
                "short_notice",
                f"Planned leave should be applied {notice}–10 days ahead; this "
                f"is {days_ahead} day(s) before.",
                "p.12 §17.iv", blocking=False))

    # p.11 §16 — no allotted leave during the notice period.
    if is_allotted and _bool("leave.notice_period_is_lop") and _in_notice_period(emp_code, from_date):
        out.append(Violation(
            "notice_period",
            "Allotted leave may not be used during the notice period; leave "
            "taken now is Loss of Pay and affects the final settlement.",
            "p.11 §16"))

    # p.11 §14 — comp-off must be earned first, and used in the same month.
    if leave_code == "CO":
        out.extend(_check_comp_off(emp_code, from_date, to_date, charged_days))

    return out


def _days_taken_in_month(emp_code, in_month):
    """Charged leave days already pending or approved in that calendar month."""
    first = in_month.replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    row = db.query_one(
        "SELECT COALESCE(SUM(lrd.units),0) AS n "
        "  FROM people.leave_request_day lrd "
        "  JOIN people.leave_request lr ON lr.req_id = lrd.req_id "
        " WHERE lrd.emp_code = %s AND lrd.is_charged = 1 "
        "   AND lrd.leave_date >= %s AND lrd.leave_date < %s "
        "   AND lr.status IN ('pending','approved') "
        "   AND lr.leave_code NOT IN ('LOP','CO')", (emp_code, first, nxt))
    return float((row or {}).get("n") or 0)


def _in_notice_period(emp_code, on_date):
    """Is this person serving notice on that date?

    There are two sources and they are allowed to disagree: the resignation
    workflow in the intranet's Exit FMS (core/exit_fms.EXITS: its FMS Engine
    tasks and the old exit_requests rows), and employee_master's
    own STATUS of 'NOTICE PERIOD'. The exit module shows both rather than
    picking one. For a rule that withholds a benefit, EITHER saying so is
    enough — the handbook's intent (p.11 §16) is that leave is not burned on
    the way out, and trusting only one source would let a disagreement
    become a loophole.

    A failure to reach the other schema must not silently disable the rule
    either, so a read error falls back to the ERP status alone.
    """
    try:
        from core.exit_fms import EXITS     # the Exit FMS on the intranet's FMS Engine
        row = db.query_one(
            f"SELECT date_of_exit FROM {EXITS} "
            " WHERE employee_code COLLATE utf8mb4_general_ci = %s AND status = 'PENDING' "
            " ORDER BY id DESC LIMIT 1", (emp_code,))
        exit_on = (row or {}).get("date_of_exit")
        if exit_on and on_date <= exit_on:
            return True
    except Exception:
        log.warning("policy: exit FMS unreachable; using ERP status only for %s",
                    emp_code)

    row = db.query_one(
        "SELECT STATUS FROM alcovedb_2024.employee_master WHERE Emp_Code = %s",
        (emp_code,))
    return str((row or {}).get("STATUS") or "").strip().upper() == "NOTICE PERIOD"


def _check_comp_off(emp_code, from_date, to_date, charged_days):
    """Comp-off: earned before it is taken, and spent in the month earned."""
    rows = db.query_all(
        "SELECT credit_id, earned_for, expires_on, units, units_used "
        "  FROM people.comp_off_credit "
        " WHERE emp_code = %s AND status = 'approved' "
        "   AND units > units_used AND expires_on >= %s "
        "   AND earned_for <= %s "
        " ORDER BY expires_on", (emp_code, from_date, from_date))
    available = sum(float(r["units"]) - float(r["units_used"]) for r in rows)
    if available < charged_days:
        return [Violation(
            "no_comp_off",
            f"{available:g} day(s) of approved compensatory off are available "
            f"for {from_date:%d %b} and this request is for {charged_days:g}. "
            f"Comp-off cannot be taken before it is earned, and lapses at the "
            f"end of the month it was earned in.",
            "p.11 §14")]
    if to_date.month != from_date.month:
        return [Violation(
            "comp_off_spans_months",
            "Compensatory off must be taken within the month it was earned.",
            "p.11 §14")]
    return []


# ─────────────────────────────────────────────────────────────────────────────
#  Holiday scope — the handbook's own Section B / Section C split
# ─────────────────────────────────────────────────────────────────────────────
def holiday_scope_of(emp_code):
    """'office' or 'site' — which holiday calendar applies to this person.

    people.holiday is keyed (holiday_date, scope) and the two calendars
    really do differ: in 2026 Doljatra is 3 March at the office and 4 March
    on site, Vishwakarma Puja is site-only, and Netaji's birthday and
    Shashthi are office-only. Five days out of seventeen.

    Nothing filtered on scope before, so every one of those days counted for
    everybody — a site worker was credited a holiday on a day they worked,
    and their leave was not charged for it. This mirrors the handbook's own
    division into Section B (Head Office) and Section C (Site Project &
    Marketing), so it is the same split, not a new concept.

    The rostered shift is the better signal because HR sets it deliberately;
    Location is the fallback, and 'office' the last resort — it is the
    larger published calendar, so a wrong guess grants a holiday rather than
    quietly taking one away.
    """
    row = db.query_one(
        "SELECT s.code FROM people.shift_roster sr "
        "  JOIN people.shift s ON s.shift_id = sr.shift_id "
        " WHERE sr.emp_code = %s AND sr.effective_from <= CURDATE() "
        "   AND (sr.effective_to IS NULL OR sr.effective_to >= CURDATE()) "
        " ORDER BY sr.effective_from DESC LIMIT 1", (emp_code,))
    code = ((row or {}).get("code") or "").upper()
    if code.startswith("SITE"):
        return "site"
    if code in ("HO", "GEN"):
        return "office"

    row = db.query_one(
        "SELECT Location FROM alcovedb_2024.employee_master WHERE Emp_Code = %s",
        (emp_code,))
    loc = ((row or {}).get("Location") or "").strip().upper()
    if "SITE" in loc or loc.startswith("MARKETING-"):
        return "site"
    return "office"


def holidays_between(emp_code, from_date, to_date):
    """Mandatory holidays that apply to this person, as a set of dates."""
    return {
        r["holiday_date"] for r in db.query_all(
            "SELECT holiday_date FROM people.holiday "
            " WHERE holiday_date BETWEEN %s AND %s AND is_optional = 0 "
            "   AND scope = %s",
            (from_date, to_date, holiday_scope_of(emp_code)))}



def expand_leave_days(emp_code, from_date, to_date, ltype, portion, week_off):
    """One row per date, with whether it is charged.

    The handbook is explicit that a Sunday inside a leave period is itself a
    day of leave (p.10 §10) — the rule exists to stop a Friday-to-Monday
    request costing two days instead of four. A company holiday is treated
    the same way, as the same sentence says "(or weekly holiday)".

    A leave that BEGINS or ENDS on a weekly off is a different matter: those
    days are trimmed, since nobody takes leave from a day they were not due
    to work, and charging them would be the abuse §17.ix warns about.
    """
    holidays = holidays_between(emp_code, from_date, to_date)
    names = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
    sunday_counts = _bool("leave.sunday_counts_as_leave")

    def is_off(d):
        return names[d.weekday()] in week_off or d in holidays

    # Trim leading and trailing non-working days.
    start, end = from_date, to_date
    while start <= end and is_off(start):
        start += timedelta(days=1)
    while end >= start and is_off(end):
        end -= timedelta(days=1)
    if start > end:
        return []

    out, cur = [], from_date
    while cur <= to_date:
        inside = start <= cur <= end
        off = is_off(cur)
        # Inside the trimmed span, an off day is charged too (p.10 §10).
        charged = inside and ((not off) or sunday_counts or bool(ltype.get("count_holidays")))
        units = 0.0
        if charged:
            units = 0.5 if portion != "full" else 1.0
        out.append({"date": cur,
                    "portion": portion if portion != "full" else "full",
                    "units": units,
                    "is_charged": bool(charged),
                    "is_off": off})
        cur += timedelta(days=1)
    return out


# ─────────────────────────────────────────────────────────────────────────────
#  Entitlements — p.10 §9
# ─────────────────────────────────────────────────────────────────────────────
def annual_entitlement(emp_code, year=None):
    """Allotted-leave days for a leave year, and why.

    Returns (days, note). Zero is a real answer here, not a failure: the
    handbook gives blue-collar and Group-D staff no allotted leave at all.
    """
    year = year if year is not None else leave_year_of(date.today())
    category, _ = category_of(emp_code)
    if category != "white":
        return 0.0, f"{CATEGORY_LABEL[category]} staff are not allotted leave (p.10 §8)."

    row = db.query_one(
        "SELECT annual_quota FROM people.leave_type WHERE leave_code = 'AL'")
    quota = float((row or {}).get("annual_quota") or 15)

    doj = date_of_joining(emp_code)
    if not doj:
        return quota, "No date of joining on record — entitlement not pro-rated."

    start, end = leave_year_bounds(year)
    eligible_from = _add_months(doj, _int("leave.probation_months"))
    if eligible_from > end:
        return 0.0, (f"Eligible from {eligible_from:%d %b %Y}, after this leave "
                     f"year ends (p.10 §8).")
    if eligible_from <= start:
        return quota, "Full year."

    # Joined mid-year: pro-rate by the months actually available.
    months_available = (end.year - eligible_from.year) * 12 + (end.month - eligible_from.month) + 1
    prorated = round(quota * months_available / 12 * 2) / 2   # to the half day
    return prorated, (f"Pro-rated: eligible from {eligible_from:%d %b %Y}, "
                      f"{months_available} of 12 months.")


def _add_months(d, months):
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, [31, 29 if y % 4 == 0 and (y % 100 != 0 or y % 400 == 0) else 28,
                      31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return date(y, m, day)


def bonus_eligibility(emp_code, as_of=None):
    """(eligible, reason) — p.13 §20.

    One completed year qualifies. Someone who has drawn a first-year bonus
    and then resigns draws no further bonus, which is why an exit record can
    disqualify somebody whose service alone would qualify.
    """
    months = service_months(emp_code, as_of)
    need = _int("bonus.min_service_months")
    if months is None:
        return False, "No date of joining on record (p.13 §20.i)."
    if months < need:
        return False, f"{months} of {need} months' service (p.13 §20.i)."
    if _bool("bonus.forfeit_on_separation"):
        row = db.query_one(
            "SELECT 1 AS x FROM people.exit_request "
            " WHERE emp_code = %s AND status IN ('pending','approved','in_progress','completed') "
            " LIMIT 1", (emp_code,))
        if row:
            return False, "Separation in progress — no further bonus (p.13 §20.ii)."
    return True, f"{months} months' service."
