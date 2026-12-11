"""
Management reports with charts (owner, Dec 2026: "rich, ready-made reports").
Read-only. Three tools and one monthly job; each tool answers with a short
findings summary for the chat and attaches a PDF (pdf_report.build, charts
included); excel=true adds the underlying tables as an .xlsx (excel_export).

  report_mis_pack(month)          monthly management MIS (full access only)
  report_department(department)   one department (full access: any; an HOD:
                                  their own team, optionally one department of it)
  report_person(person)           "person 360" for HOD reviews (scope as
                                  tasks.resolve_people / insights.resolve_fuzzy)
  JOB mis_pack_monthly            1st of the month, 10:00-10:59, last month's
                                  MIS PDF to the bot owner(s) (features.owner_admin
                                  .owner_phones = config.ADMIN_PHONES + OWNER_CODES'
                                  WhatsApp numbers, as features/bot_health.py).
                                  Env MIS_PACK_MONTHLY, default OFF.

DEFINITIONS (portal = New Intrasite V2/APP.py). Nothing is re-defined here:
  Pending / overdue now  features.insights.snapshot(): the Master Pending &
             Complete dashboard sources (_pc_fetch_all_sources :32799 -> every
             FMS _pc_fetch_pending_db :31476, Support Ticket :31625, ERP Bill /
             Billing Data :31759, Checklist :31852, Gate In/Out :31942, RFI
             :32016), inactive doers dropped (_pc_drop_inactive :31453),
             deadlines before 1 Apr 2026 dropped (_build_pc_dashboard_data
             :33088), + open Delegations. Overdue = deadline passed (:33018).
  Ageing     days past the deadline of those overdue items, in buckets.
  Bottlenecks  features.insights.bottlenecks(): (source, step) ranked by delay
             load = sum of days overdue, with its data-derived "how to clear".
  Due / done / on time (trends)  insights._agg_sql (tasks.py's EM Report rules
             for Checklist, Delegation, Support Ticket; APP._em_pct :3975),
             only bucketed here by week or month of the deadline. On-time % =
             items done by their deadline / items due (the scorecard's
             measure). WND % = -(pending / total), WND on-time % =
             -(delayed / done) (APP._em_pct :3975), the EM Report's own ratios
             over these three sources. FMS steps, MOM, PMS, Group D are NOT in
             the trend lines (that is the official EM Report's combined row,
             _em_employee_week_rows_legacy :7249, which the read-only path
             cannot reproduce); FMS step completions appear as period totals
             (insights.fms_completions, EM doer rules _em_stage_doer_expr :5001).
  Per-person table  features.insights.scorecard() (its definitions).
  Quality returns  features.quality.all_rows(): QUALITY_FMS_CONFIG :2105,
             _quality_all_rows :3414, QWND = _score_from :2842
             -(returns / max(total, returns)).
  Delegations opened / closed  alcovedb_2024.delegation_tasks, latest row per
             task_id (as tasks.py): opened = created_at in the month, closed =
             status 'Complete' with final_complete_date in the month (insert
             APP.py:15088 / :16315: emp_code = receiver, created_by = giver).
             A delegation shifted to another week gets a NEW task_id
             (APP.py:15590), so it counts as opened again.
  Tickets opened / closed  alcovedb_2024.support_tickets: opened =
             submitted_date (APP.py:12586 insert), closed = status 'Complete'
             with COALESCE(actual_time, action_time) in the month (tasks.py).
  Open at month end (reconstructed)  Delegation / Ticket items created by the
             month end and not closed by then (cancelled ones left out: their
             cancel date is not kept); deadline on or after 1 Apr 2026.
  Pending month-on-month  the portal keeps no history of pending counts. The
             bot records each MIS build's per-source counts (store
             "reports_mgmt.pending.YYYY-MM"; the 1st-of-month job makes the
             month-end one). Until a record exists, FMS schemas fall back to
             the anomaly watch's daily step snapshot (features.anomaly,
             store "anomaly.snap.<date>", kept 35 days).
"""

import logging
import os
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

import features
import tasks

log = logging.getLogger("features.reports_mgmt")

NAME = "reports_mgmt"
PROMPT = ("- Management reports (PDF with charts; excel=true adds the tables): report_mis_pack (full access) = "
          "monthly MIS: summary, pending by FMS / source vs last month, ageing, bottlenecks, on-time % trend by "
          "department, quality returns, delegations and tickets opened vs closed, needs-attention list. "
          "report_department = one department (HOD: own team): pending now, 12-week on-time and completed trend, "
          "per-person table, top delays. report_person = person 360 for reviews: open work, trend, EM history, "
          "quality returns, oldest items, delegations given vs received. Read back the 'summary' lines.")

REC = "reports_mgmt.pending."            # + YYYY-MM -> {"as_of", "by": {source: [pending, overdue]}}
_COLL = "COLLATE utf8mb4_general_ci"
MIN_ITEMS_PCT = 10                       # a department / week needs this many due items for a % to be shown
AGE_BUCKETS = ((0, 7, "0-7 days"), (7, 15, "8-15 days"), (15, 30, "16-30 days"), (30, 60, "31-60 days"),
               (60, 90, "61-90 days"), (90, 10 ** 6, "over 90 days"))
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                       "nov", "dec"), 1)}


# ── small helpers ───────────────────────────────────────────────────────────
def _ins():
    from features import insights
    return insights


def _qual():
    from features import quality
    return quality


def _int(v):
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _pct(part, whole, min_whole=1):
    return round(100.0 * part / whole, 1) if whole and whole >= min_whole else None


def _fmt_pct(v):
    return "-" if v is None else f"{v:g}%"


def _safe(fn, label, failed, default=None):
    try:
        return fn()
    except tasks.mcp_client.NotConnected:
        raise
    except tasks.ScopeError:
        raise
    except Exception as exc:  # noqa: BLE001 - one source failing must not lose the report
        log.warning("%s failed: %s", label, exc)
        failed.append(f"{label}: {str(exc)[:140]}")
        return default


def _month_bounds(y, m):
    a = date(y, m, 1)
    b = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    return a, b


def _shift_month(y, m, k):
    i = y * 12 + (m - 1) + k
    return i // 12, i % 12 + 1


def parse_month(text, today=None):
    """'', 'last' -> last full month; 'this' -> this month to date; '2026-11',
    '11/2026', 'Nov 2026', 'november' -> that month. Returns (year, month)."""
    today = today or tasks.now().date()
    t = str(text or "").strip().lower()
    if t in ("", "last", "last_month", "previous", "prev"):
        return _shift_month(today.year, today.month, -1)
    if t in ("this", "this_month", "current"):
        return today.year, today.month
    m = re.fullmatch(r"(\d{4})[-/ ](\d{1,2})", t) or None
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
    else:
        m = re.fullmatch(r"(\d{1,2})[-/ ](\d{4})", t)
        if m:
            y, mo = int(m.group(2)), int(m.group(1))
        else:
            m = re.fullmatch(r"([a-z]{3})[a-z]*[ ,'-]*(\d{2,4})?", t)
            if not m or m.group(1) not in _MONTHS:
                raise tasks.ScopeError("Give the month as 'last', 'this', '2026-11' or 'Nov 2026'.")
            mo = _MONTHS[m.group(1)]
            if m.group(2):
                y = int(m.group(2)) + (2000 if len(m.group(2)) == 2 else 0)
            else:
                y = today.year if mo <= today.month else today.year - 1
    if not 1 <= mo <= 12:
        raise tasks.ScopeError("Month must be 1-12.")
    if (y, mo) > (today.year, today.month):
        raise tasks.ScopeError("That month has not started yet.")
    if date(y, mo, 1) < date(tasks.EM_START.year, tasks.EM_START.month, 1):
        raise tasks.ScopeError(f"The portal's reports start in {tasks.EM_START:%B %Y}.")
    return y, mo


def _weeks(n):
    n = max(4, min(int(n or 12), 26))
    today = tasks.now().date()
    mon = today - timedelta(days=today.weekday())
    first = max(mon - timedelta(days=7 * (n - 1)), tasks.EM_START)
    first -= timedelta(days=first.weekday())
    out, d = [], first
    while d <= mon:
        out.append(d)
        d += timedelta(days=7)
    return out


# ── bucketed EM counts (insights._agg_sql + a week / month bucket) ─────────
def _bucket_col(kind):
    ins = _ins()
    return {"checklist": "c.dates", "delegation": ins._PLAN_D, "ticket": ins._PLAN_S}[kind]


def _bucket_expr(col, grain):
    if grain == "month":
        return f"DATE_FORMAT({col}, '%Y-%m')"
    return f"DATE_FORMAT(DATE_SUB(DATE({col}), INTERVAL WEEKDAY({col}) DAY), '%Y-%m-%d')"


def bucketed_sql(kind, lo, hi, lst, grain, by_dept=False):
    """insights._agg_sql(kind ...) grouped by person AND week / month of the
    deadline; by_dept rolls it up to the employee's current department."""
    sql, db = _ins()._agg_sql(kind, lo, hi, lst)
    head, sep, tail = sql.partition(" AS emp, ")
    body = (head + sep + f"{_bucket_expr(_bucket_col(kind), grain)} AS bk, " + tail).rstrip()
    if not sep or not body.endswith("GROUP BY emp"):
        raise RuntimeError(f"unexpected {kind} SQL shape from insights._agg_sql")
    body = body[:-len("GROUP BY emp")] + "GROUP BY emp, bk"
    if by_dept:
        body = ("SELECT TRIM(e.Department) AS dept, x.bk, SUM(x.total) AS total, SUM(x.done) AS done, "
                f"SUM(x.late) AS late FROM ({body}) x JOIN alcovedb_2024.Employee_Master e "
                "ON CONVERT(UPPER(TRIM(e.Emp_Code)) USING utf8mb4) COLLATE utf8mb4_general_ci = "
                "CONVERT(x.emp USING utf8mb4) COLLATE utf8mb4_general_ci "
                "WHERE UPPER(TRIM(COALESCE(e.STATUS,''))) <> 'INACTIVE' GROUP BY dept, x.bk")
    return body, db


def em_buckets(codes, a, b, grain, by_dept=False):
    """{(dept or '', bucket): [due, done, late]} for Checklist + Delegation +
    Support Ticket deadlines a..b (dates), every person when codes is None."""
    ins = _ins()
    t_now = tasks.now().replace(tzinfo=None)
    lo = ins._sql_dt(a)
    hi = f"'{min(datetime.combine(b, datetime.max.time()), t_now):%Y-%m-%d %H:%M:%S}'"
    out, failed = defaultdict(lambda: [0, 0, 0]), []
    parts = ins._chunks(sorted(codes)) if codes is not None else [None]
    for kind in ("checklist", "delegation", "ticket"):
        for part in parts:
            def one(kind=kind, part=part):
                sql, db = bucketed_sql(kind, lo, hi, tasks._in_list(part) if part else "", grain, by_dept)
                return tasks._q(sql, database=db, limit=10000)
            rows = _safe(one, f"{kind} trend", failed, [])
            for r in rows:
                k = (str(r.get("dept") or "(no department)").strip() if by_dept else "", str(r.get("bk") or ""))
                acc = out[k]
                acc[0] += _int(r.get("total"))
                acc[1] += _int(r.get("done"))
                acc[2] += _int(r.get("late"))
    return dict(out), failed


def _per_bucket(buckets, keys):
    """[(key, due, done, on_time, on_time_pct)] summed over departments."""
    tot = defaultdict(lambda: [0, 0, 0])
    for (_d, bk), v in buckets.items():
        for i in range(3):
            tot[bk][i] += v[i]
    out = []
    for k in keys:
        due, done, late = tot.get(k, [0, 0, 0])
        out.append((k, due, done, done - late, _pct(done - late, due)))
    return out


# ── open-work helpers (insights.snapshot) ──────────────────────────────────
def _by_source(items):
    by = {}
    for it in items:
        x = by.setdefault(it["source"], [0, 0])
        x[0] += 1
        x[1] += it["days_over"] is not None
    return by


def _ageing(items):
    """{bucket label: Counter(kind)} of overdue items."""
    out = {lab: Counter() for _a, _b, lab in AGE_BUCKETS}
    for it in items:
        d = it["days_over"]
        if d is None:
            continue
        for lo, hi, lab in AGE_BUCKETS:
            if lo <= d < hi or (lo == 0 and d < 0):
                out[lab][it["kind"]] += 1
                break
    return out


def _item_row(it, info, steps):
    ins = _ins()
    step = (steps.get((it["db"], (it["stage"] or "").upper())) or {}).get("title") if it["kind"] == "FMS" else None
    return [it["source"], it["task_id"], it["task"][:80], (f"{it['stage']} {step}".strip() if step else it["stage"]) or "-",
            ", ".join(ins._name(info, c) for c in it["doers"][:2]) or "(no doer)",
            it["deadline"].strftime("%d %b %Y") if it["deadline"] else "", int(it["days_over"] or 0)]


ITEM_COLS = ["Source", "Task #", "Task", "Step", "With", "Due", "Days over"]


# ── pending records (month-on-month) ────────────────────────────────────────
def _record(snap, key_month=None):
    import store
    as_of = snap["as_of"]
    if key_month is None:   # a snapshot on the 1st / 2nd stands for the month that just ended
        key_month = (f"{as_of:%Y-%m}" if as_of.day > 2 else
                     "%04d-%02d" % _shift_month(as_of.year, as_of.month, -1))
    km = key_month
    try:
        store.put(REC + km, {"as_of": as_of.strftime("%Y-%m-%d %H:%M"),
                             "by": {k: list(v) for k, v in _by_source(snap["items"]).items()}})
    except Exception as exc:  # noqa: BLE001 - a record is a nice-to-have
        log.warning("pending record not saved: %s", exc)


def _month_end_record(y, m):
    """({source: [pending, overdue]}, label) at the end of month y-m, from the
    bot's records, else FMS only from the anomaly watch's daily snapshot."""
    import store
    cur = store.get(REC + f"{y:04d}-{m:02d}")
    if isinstance(cur, dict) and cur.get("by"):
        return cur["by"], f"recorded {cur.get('as_of')}"
    from features import anomaly
    ins = _ins()
    end = _month_bounds(y, m)[1]
    for back in range(0, 4):
        d = end - timedelta(days=back)
        s = store.get(anomaly.SNAP + d.isoformat())
        if isinstance(s, dict) and s:
            by = defaultdict(lambda: [0, 0])
            for k, v in s.items():
                db = k.split("|", 1)[0]
                by[_safe(lambda db=db: ins._title_of(db), "FMS title", [], db) or db][0] += _int((v or [0])[0])
            return dict(by), f"FMS only, anomaly snapshot of {d:%d %b %Y}"
    return {}, ""


# ── flows: delegations / tickets opened, closed, open at month end ─────────
def _flow_sql(kind, months):
    """One SELECT with opened_i, closed_i, open_end_i for each (a, b) month."""
    cols = []
    if kind == "delegation":
        created, closed = "d.created_at", "d.final_complete_date"
        done, open_ = "d.status = 'Complete'", "d.status NOT IN ('Complete','Cancel')"
        plan = _ins()._PLAN_D
        src = ("FROM alcovedb_2024.delegation_tasks d JOIN (SELECT MAX(id) AS mid FROM alcovedb_2024.delegation_tasks "
               "GROUP BY task_id) L ON L.mid = d.id WHERE d.status <> 'Cancel'")
    else:
        created, closed = "s.submitted_date", "COALESCE(s.actual_time, s.action_time)"
        done, open_ = "s.status = 'Complete'", "s.status IN ('Pending','Revision','Re-Open')"
        plan = "COALESCE(s.new_complete_date, s.complete_date)"           # APP.py:31625 planned_end_time
        src = "FROM alcovedb_2024.support_tickets s WHERE s.status IS NOT NULL AND s.status <> 'Cancel'"
    for i, (a, b) in enumerate(months):
        lo, hi = f"'{a:%Y-%m-%d} 00:00:00'", f"'{b:%Y-%m-%d} 23:59:59'"
        cols += [f"SUM({created} >= {lo} AND {created} <= {hi}) AS opened_{i}",
                 f"SUM({done} AND {closed} >= {lo} AND {closed} <= {hi}) AS closed_{i}",
                 f"SUM({created} <= {hi} AND {plan} >= '{tasks.EM_START:%Y-%m-%d}' AND "
                 f"({open_} OR ({done} AND {closed} > {hi}))) AS open_end_{i}"]
    return f"SELECT {', '.join(cols)} {src}"


def flows(months):
    """{kind: [{opened, closed, open_end}] per month}, failed."""
    failed, out = [], {}
    for kind in ("delegation", "ticket"):
        rows = _safe(lambda kind=kind: tasks._q(_flow_sql(kind, months), limit=1), f"{kind} flow", failed, None)
        if rows is None:
            continue
        r = rows[0] if rows else {}
        out[kind] = [{"opened": _int(r.get(f"opened_{i}")), "closed": _int(r.get(f"closed_{i}")),
                      "open_end": _int(r.get(f"open_end_{i}"))} for i in range(len(months))]
    return out, failed


# ── quality ─────────────────────────────────────────────────────────────────
def _quality_by(rows, key):
    by = defaultdict(lambda: [0, 0])
    for r in rows:
        x = by[key(r)]
        x[0] += 1
        x[1] += r.get("decision") == "No"
    return by


# ── files ───────────────────────────────────────────────────────────────────
def _attach(state, data, fname, mime="application/pdf"):
    files = state.setdefault("files", [])
    if len(files) < 5:
        files.append((data, fname, mime))
        return True
    return False


def _excel(state, title, sheets, scope):
    from features import excel_export
    if not excel_export.available():
        return "Excel needs openpyxl on the bot server; not installed."
    sheets = [(n, c, r) for n, c, r in sheets if c and r]
    if not sheets:
        return "No table rows for Excel."
    data = excel_export.build(title, sheets, prepared_for=scope.me.get("name", ""))
    fname = excel_export._file_name(title)
    return "attached" if _attach(state, data, fname, excel_export.XLSX_MIME) else "not attached: 5 files already"


def _slug(s):
    return re.sub(r"[^A-Za-z0-9]+", "_", str(s)).strip("_")[:40] or "report"


# ═══ 1. monthly MIS pack ════════════════════════════════════════════════════
def mis_pack(scope, month="", record_as=None):
    if not scope.all_access:
        raise tasks.ScopeError("The management MIS pack is for the full-access team.")
    ins, qual = _ins(), _qual()
    y, m = parse_month(month)
    a, b = _month_bounds(y, m)
    label = f"{a:%B %Y}"
    months = [_month_bounds(*_shift_month(y, m, k)) for k in range(-5, 1)]
    mlabels = [f"{x:%b %y}" for x, _ in months]
    mkeys = [f"{x:%Y-%m}" for x, _ in months]
    failed = []

    # pending now vs last month end
    snap = ins.snapshot()
    failed += snap["failed"]
    items = snap["items"]
    now = snap["as_of"]
    _record(snap, record_as)
    by_now = _by_source(items)
    by_ = (now.year, now.month) if now.day > 2 else _shift_month(now.year, now.month, -1)
    py, pm = _shift_month(*by_, -1)
    prev, prev_label = _month_end_record(py, pm)
    pend_rows = []
    for src in sorted(set(by_now) | set(prev), key=lambda s: -(by_now.get(s, [0])[0])):
        n_now, o_now = by_now.get(src, [0, 0])
        p = prev.get(src)
        pend_rows.append([src, p[0] if p else "", n_now, (n_now - p[0]) if p else "",
                          (f"{_pct(n_now - p[0], p[0]):+g}%" if p and p[0] else ""), o_now])
    tot_now = len(items)
    over_now = sum(1 for it in items if it["days_over"] is not None)
    tot_prev = sum(v[0] for v in prev.values()) if prev and "FMS only" not in prev_label else None

    ages = _ageing(items)
    kinds = sorted({k for c in ages.values() for k in c}, key=lambda k: -sum(c[k] for c in ages.values()))
    age_rows = [[lab] + [ages[lab][k] for k in kinds] + [sum(ages[lab].values())] for _a, _b, lab in AGE_BUCKETS]
    over30 = sum(sum(ages[lab].values()) for _a, _b, lab in AGE_BUCKETS[3:])
    over90 = sum(ages["over 90 days"].values())

    # bottlenecks (insights)
    bn = _safe(lambda: ins.bottlenecks(scope, days=30, top=8), "bottlenecks", failed, None)
    top_bn = (bn or {}).get("top_bottlenecks", [])

    # on-time % by department, 6 months
    dep, f = em_buckets(None, months[0][0], b, "month", by_dept=True)
    failed += f
    dep_tot = defaultdict(int)
    for (d, _bk), v in dep.items():
        dep_tot[d] += v[0]
    top_depts = [d for d, n in sorted(dep_tot.items(), key=lambda kv: -kv[1]) if n][:6]

    def dep_pct(d, k):
        v = dep.get((d, k), [0, 0, 0])
        return _pct(v[1] - v[2], v[0], MIN_ITEMS_PCT)
    company = _per_bucket(dep, mkeys)
    dep_rows = []
    for d in sorted(dep_tot, key=lambda d: -dep_tot[d]):
        cur, prv = dep_pct(d, mkeys[-1]), dep_pct(d, mkeys[-2])
        v = dep.get((d, mkeys[-1]), [0, 0, 0])
        dep_rows.append([d, v[0], v[1], v[1] - v[2], _fmt_pct(cur), _fmt_pct(prv),
                         (f"{cur - prv:+.1f}" if cur is not None and prv is not None else "")])

    # quality returns by FMS (the month)
    qrows = _safe(lambda: qual.all_rows(a, min(b, now.date())), "quality", failed, None)
    q_by = {}
    if qrows is not None:
        qrows, qerr = qrows
        failed += qerr
        q_by = _quality_by(qrows, lambda r: r.get("fms_name") or "-")
    q_rows = [[k, v[0], v[1], f"{qual.score_from(v[1], v[0]):.1f}%"]
              for k, v in sorted(q_by.items(), key=lambda kv: (-kv[1][1], -kv[1][0]))]
    q_tot, q_ret = sum(v[0] for v in q_by.values()), sum(v[1] for v in q_by.values())

    fl, f = flows(months)
    failed += f

    # needs attention
    attention = []
    for r in top_bn[:4]:
        if r.get("overdue"):
            how = (r.get("how_to_clear") or [""])[0]
            attention.append(f"{r['source']} {r.get('step_title') or r['step']}: {r['overdue']} overdue, oldest "
                             f"{r['oldest_days_overdue']} days. {how}".strip())
    for src, pv, nv, dlt, pc, _o in pend_rows:
        if isinstance(dlt, int) and pv and dlt >= 10 and dlt >= 0.2 * pv:
            attention.append(f"{src}: pending up from {pv} to {nv} since the last month end ({pc}).")
    for d in dep_tot:
        cur, prv = dep_pct(d, mkeys[-1]), dep_pct(d, mkeys[-2])
        if cur is not None and prv is not None and prv - cur >= 10:
            attention.append(f"{d}: on-time % went from {prv:g}% to {cur:g}% in {label}.")
    for k, v in q_by.items():
        if v[1] >= 5 and qual.score_from(v[1], v[0]) <= -10:
            attention.append(f"Quality, {k}: {v[1]} returns of {v[0]} checked ({qual.score_from(v[1], v[0]):.1f}%).")
    unassigned = sum(1 for it in items if not it["doers"])
    if unassigned:
        attention.append(f"{unassigned} pending item(s) have no doer on record: assign one.")
    if over90:
        attention.append(f"{over90} item(s) are over 90 days overdue: review for closure, cancellation or escalation.")
    attention = attention[:12]

    # executive summary
    findings = []
    chg = (f", {tot_now - tot_prev:+d} vs the last month end" if tot_prev else "")
    findings.append(f"{tot_now} items pending now, {over_now} overdue ({_pct(over_now, tot_now) or 0:g}%){chg}.")
    if over_now:
        findings.append(f"{over30} overdue items ({_pct(over30, over_now):g}% of overdue) are more than 30 days "
                        f"past the deadline; {over90} more than 90 days.")
    if top_bn:
        t = top_bn[0]
        findings.append(f"Largest delay: {t['source']} {t.get('step_title') or t['step']} - {t['overdue']} overdue, "
                        f"{t['delay_load_days']} days of delay in total.")
    c_cur, c_prev = company[-1][4], company[-2][4]
    if c_cur is not None:
        rng = [p for p in (dep_pct(d, mkeys[-1]) for d in dep_tot) if p is not None]
        findings.append(f"On-time {c_cur:g}% in {label} ({company[-1][3]} of {company[-1][1]} due items)"
                        + (f", {c_cur - c_prev:+.1f} points vs {mlabels[-2]}" if c_prev is not None else "")
                        + (f"; departments ranged {min(rng):g}%-{max(rng):g}%" if len(rng) > 1 else "") + ".")
    if q_tot:
        worst = max(q_by.items(), key=lambda kv: kv[1][1])
        findings.append(f"Quality: {q_ret} returns of {q_tot} checked tasks ({qual.score_from(q_ret, q_tot):.1f}%); "
                        f"most returns in {worst[0]} ({worst[1][1]}).")
    for kind, lab in (("delegation", "Delegations"), ("ticket", "Support tickets")):
        if kind in fl:
            x = fl[kind][-1]
            findings.append(f"{lab}: {x['opened']} opened, {x['closed']} closed in {label}; {x['open_end']} open at "
                            "the month end.")
    findings = findings[:5]

    data = {"month": label, "as_of": now.strftime("%d %b %Y %H:%M"), "summary": findings,
            "pending_now": tot_now, "overdue_now": over_now, "compared_with": prev_label or "no earlier record",
            "needs_attention": attention, **({"sources_failed": failed[:8]} if failed else {})}

    # PDF
    top_src = [r for r in pend_rows if r[2] or r[1]][:12]
    secs = [{"heading": "Executive summary", "text": "\n".join(f"{i}. {s}" for i, s in enumerate(findings, 1))},
            {"heading": "Needs attention", "text": "\n".join(f"- {s}" for s in attention) or "Nothing flagged."}]
    charts = [{"type": "bar", "title": "Pending by source: last month end vs now", "labels": [r[0] for r in top_src],
               "series": ([{"name": "Last month end", "values": [r[1] or 0 for r in top_src]}] if prev else [])
               + [{"name": "Now", "values": [r[2] for r in top_src]}]}]
    trend_series = [{"name": f"{lab} open", "values": [x["open_end"] for x in fl[k]]}
                    for k, lab in (("delegation", "Delegations"), ("ticket", "Tickets")) if k in fl]
    if trend_series:
        charts.append({"type": "line", "title": "Open at month end (reconstructed)", "labels": mlabels,
                       "series": trend_series})
    secs.append({"heading": "Pending by FMS / source", "charts": charts,
                 "text": f"Now = {data['as_of']}. Last month end: {prev_label or 'no record yet'}.",
                 "table": {"columns": ["Source", "Last month end", "Now", "Change", "Change %", "Overdue now"],
                           "rows": pend_rows}})
    secs.append({"heading": "Overdue ageing", "charts": [{
        "type": "stacked", "title": "Overdue items by days past deadline", "labels": [r[0] for r in age_rows],
        "series": [{"name": k, "values": [ages[lab][k] for _a, _b, lab in AGE_BUCKETS]} for k in kinds[:8]]}],
        "table": {"columns": ["Days overdue"] + kinds + ["Total"], "rows": age_rows}})
    if bn is not None:
        secs.append({"heading": "Top bottleneck steps (last 30 days)", "charts": [{
            "type": "hbar", "title": "Delay load (sum of days overdue)",
            "labels": [f"{r['source'][:16]} {r['step']}" for r in top_bn],
            "series": [{"name": "Delay load", "values": [r["delay_load_days"] for r in top_bn]}]}],
            "table": {"columns": ["#", "Source", "Step", "Pending", "Overdue", "Oldest (days)", "How to clear"],
                      "rows": [[r["rank"], r["source"], f"{r['step']} {r.get('step_title', '')}".strip(), r["pending"],
                                r["overdue"], r["oldest_days_overdue"], " ".join(r.get("how_to_clear", [])[:2])]
                               for r in top_bn]}})
    # pdf_report draws a missing point as 0: plot only months the company has figures for, and only
    # departments with a figure in each of them (all departments stay in the table).
    shown = [i for i, c in enumerate(company) if c[4] is not None]
    shown = list(range(shown[0], len(company))) if shown else []
    line_depts = [d for d in top_depts if all(dep_pct(d, mkeys[i]) is not None for i in shown)][:6]
    secs.append({"heading": "On-time % by department (Checklist, Delegation, Support Ticket)", "charts": [{
        "type": "line", "title": "On-time % trend, largest departments", "labels": [mlabels[i] for i in shown],
        "series": [{"name": "Company", "values": [company[i][4] or 0 for i in shown]}]
        + [{"name": d[:24], "values": [dep_pct(d, mkeys[i]) for i in shown]} for d in line_depts]}]
        if len(shown) >= 2 else [],
        "text": f"On-time % = done by the deadline / due; a department needs {MIN_ITEMS_PCT}+ due items in a month.",
        "table": {"columns": ["Department", "Due", "Done", "On time", f"On-time % {mlabels[-1]}",
                              f"On-time % {mlabels[-2]}", "Change (points)"], "rows": dep_rows}})
    if qrows is not None:
        secs.append({"heading": f"Quality returns by FMS ({label})", "charts": [{
            "type": "hbar", "title": "Returns", "labels": [r[0][:28] for r in q_rows[:12]],
            "series": [{"name": "Returns", "values": [r[2] for r in q_rows[:12]]}]}] if q_rows else [],
            "text": "QWND = -(returns / checked); 0% is best." if q_rows else "No checked tasks in the month.",
            "table": {"columns": ["FMS", "Checked", "Returns", "QWND"], "rows": q_rows}})
    for kind, lab in (("delegation", "Delegations"), ("ticket", "Support tickets")):
        if kind in fl:
            secs.append({"heading": f"{lab} opened vs closed", "charts": [{
                "type": "bar", "title": f"{lab} per month", "labels": mlabels,
                "series": [{"name": "Opened", "values": [x["opened"] for x in fl[kind]]},
                           {"name": "Closed", "values": [x["closed"] for x in fl[kind]]}]}],
                "table": {"columns": ["Month", "Opened", "Closed", "Net", "Open at month end"],
                          "rows": [[mlabels[i], x["opened"], x["closed"], x["opened"] - x["closed"], x["open_end"]]
                                   for i, x in enumerate(fl[kind])]}})
    secs.append({"heading": "Definitions", "text": DEFS_TEXT})
    if failed:
        secs.append({"heading": "Not available", "text": "\n".join(failed[:8])})
    sheets = [("Pending by source", ["Source", "Last month end", "Now", "Change", "Change %", "Overdue now"], pend_rows),
              ("Ageing", ["Days overdue"] + kinds + ["Total"], age_rows),
              ("Departments", ["Department", "Due", "Done", "On time", "On-time %", "Prev on-time %", "Change"], dep_rows),
              ("Quality by FMS", ["FMS", "Checked", "Returns", "QWND"], q_rows),
              ("Flows", ["Month", "Kind", "Opened", "Closed", "Open at month end"],
               [[mlabels[i], k, x["opened"], x["closed"], x["open_end"]] for k in fl for i, x in enumerate(fl[k])])]
    return data, secs, sheets


DEFS_TEXT = ("Pending = the Master Pending & Complete dashboard's sources (every FMS, Support Ticket, Checklist, "
             "ERP Bill / Billing Data, Gate In/Out, RFI) plus open Delegations; inactive doers and deadlines before "
             "1 Apr 2026 left out. Overdue = deadline passed. Due / done / on time = Checklist, Delegation and "
             "Support Ticket items by deadline, with the EM Report's rules (FMS steps, MOM, PMS, Group D are not in "
             "these trend lines). Quality = the Quality MIS (returns at checker steps). Pending last month end = "
             "the bot's own record (the portal keeps no history).")


# ═══ 2. department report ═══════════════════════════════════════════════════
def _hod_team(scope):
    mine = {scope.me["emp_code"], *scope.me.get("aliases", [])}
    team = tasks._codes_where(f"UPPER(TRIM(HOD_ID)) {_COLL} IN ({tasks._in_list(mine)})")
    return (team | mine) & (scope.codes | mine)


def _dept_people(scope, department):
    """(codes, label, scope to score with, scorecard kwargs, bottleneck kwargs).
    An HOD is scored through a scope narrowed to their own team."""
    ins = _ins()
    dep = ins._safe_text(department, 40)
    if scope.all_access:
        if len(dep) < 2:
            raise tasks.ScopeError("Name the department.")
        return ins._department_codes(scope, dep), dep, scope, {"department": dep}, {"department": dep}
    if not scope.is_hod:
        raise tasks.ScopeError("The department report is for the full-access team and HODs (own team).")
    team = _hod_team(scope)
    label = "your team"
    if dep and dep.lower() not in ("team", "my team"):
        info = ins.people(team)
        team = {c for c in team if dep.lower() in (info.get(c) or {}).get("department", "").lower()}
        if not team:
            raise tasks.ScopeError(f"No one in your team is in a department like '{dep}'.")
        label = f"{dep} (your team)"
    narrow = tasks.Scope(scope.me, set(team), all_access=False, is_hod=True)
    narrow.phone = scope.phone
    return sorted(team), label, narrow, {"who": "team"}, {}


def department(scope, department_text="", weeks=12):
    ins = _ins()
    codes, label, sc_scope, sc_kwargs, bn_kwargs = _dept_people(scope, department_text)
    if len(codes) > 800:
        raise tasks.ScopeError("Too many people for one report: name a narrower department.")
    failed = []
    wk = _weeks(weeks)
    a, b = wk[0], tasks.now().date()
    info = ins.people(codes)
    depts = Counter((info.get(c) or {}).get("department") or "(none)" for c in codes)

    snap = ins.snapshot()
    failed += snap["failed"]
    items = ins._visible(sc_scope, snap["items"], codes)
    by_src = _by_source(items)
    src_rows = [[s, v[0], v[1]] for s, v in sorted(by_src.items(), key=lambda kv: (-kv[1][1], -kv[1][0]))]
    over = [it for it in items if it["days_over"] is not None]

    bk, f = em_buckets(codes, a, b, "week")
    failed += f
    keys = [d.isoformat() for d in wk]
    trend = _per_bucket(bk, keys)
    wl = [f"{d:%d %b}" for d in wk]

    st = {}
    _safe(lambda: ins.scorecard(sc_scope, period="range", date_from=a.isoformat(), date_to=b.isoformat(), state=st,
                                **sc_kwargs), "per-person table", failed, None)
    sc_tab = st.get("last_table") or {"columns": [], "rows": []}
    cols = sc_tab["columns"]
    want = ["Name", "Due", "Done", "On time %", "Pending now", "Overdue now", "Oldest overdue (days)", "FMS steps done"]
    idx = [cols.index(c) for c in want if c in cols]
    person_rows = [[r[i] for i in idx] for r in sc_tab["rows"]]

    bn = _safe(lambda: ins.bottlenecks(sc_scope, top=6, **bn_kwargs), "top delays", failed, None)
    top_bn = (bn or {}).get("top_bottlenecks", [])

    steps = _safe(ins.fms_steps, "FMS steps", failed, {}) or {}
    oldest = sorted(over, key=lambda it: -it["days_over"])[:10]
    oinfo = ins.people({c for it in oldest for c in it["doers"]})
    due = sum(t[1] for t in trend)
    ont = sum(t[3] for t in trend)
    last4 = trend[-4:]
    prev4 = trend[-8:-4]
    p_last = _pct(sum(t[3] for t in last4), sum(t[1] for t in last4))
    p_prev = _pct(sum(t[3] for t in prev4), sum(t[1] for t in prev4))
    findings = [f"{len(codes)} active people" + (f" in {len(depts)} departments" if len(depts) > 1 else "") + ".",
                f"Pending now {len(items)}, overdue {len(over)}" +
                (f"; most overdue in {src_rows[0][0]} ({src_rows[0][2]})" if src_rows and src_rows[0][2] else "") + "."]
    if due:
        findings.append(f"On time {_pct(ont, due):g}% over {len(wk)} weeks ({ont} of {due} due items)"
                        + (f"; last 4 weeks {p_last:g}% vs {p_prev:g}% the 4 before" if p_last is not None
                           and p_prev is not None else "") + ".")
    if top_bn:
        t = top_bn[0]
        findings.append(f"Largest delay: {t['source']} {t.get('step_title') or t['step']} ({t['overdue']} overdue, "
                        f"oldest {t['oldest_days_overdue']} days).")
    if oldest:
        o = oldest[0]
        findings.append(f"Oldest overdue item: {o['source']} '{o['task'][:50]}', {int(o['days_over'])} days.")
    data = {"department": label, "people": len(codes), "weeks": len(wk), "summary": findings,
            "pending_now": len(items), "overdue_now": len(over),
            **({"departments": dict(depts.most_common(8))} if len(depts) > 1 else {}),
            **({"sources_failed": failed[:8]} if failed else {})}

    secs = [{"heading": "Summary", "text": "\n".join(f"- {s}" for s in findings)},
            {"heading": "Pending and overdue now by source", "charts": [{
                "type": "bar", "title": "Pending / overdue now", "labels": [r[0] for r in src_rows[:12]],
                "series": [{"name": "Pending", "values": [r[1] for r in src_rows[:12]]},
                           {"name": "Overdue", "values": [r[2] for r in src_rows[:12]]}]}],
             "table": {"columns": ["Source", "Pending", "Overdue"], "rows": src_rows}},
            {"heading": f"{len(wk)}-week trend (Checklist, Delegation, Support Ticket)", "charts": [
                {"type": "line", "title": "On-time % per week (a week with nothing due shows 0)", "labels": wl,
                 "series": [{"name": "On-time %", "values": [t[4] or 0 for t in trend]}]},
                {"type": "line", "title": "Completed per week", "labels": wl,
                 "series": [{"name": "Done", "values": [t[2] for t in trend]},
                            {"name": "Due", "values": [t[1] for t in trend]}]}],
             "table": {"columns": ["Week of", "Due", "Done", "On time", "On-time %"],
                       "rows": [[wl[i], t[1], t[2], t[3], _fmt_pct(t[4])] for i, t in enumerate(trend)]}},
            {"heading": "Per person", "text": "Over the same weeks (insights scorecard: Checklist, Delegation, "
                                             "Support Ticket and FMS steps).",
             "table": {"columns": [cols[i] for i in idx], "rows": person_rows}}]
    if top_bn:
        secs.append({"heading": "Top delays and likely causes", "table": {
            "columns": ["Source", "Step", "Pending", "Overdue", "Oldest (days)", "Cause / how to clear"],
            "rows": [[r["source"], f"{r['step']} {r.get('step_title', '')}".strip(), r["pending"], r["overdue"],
                      r["oldest_days_overdue"], " ".join(r.get("how_to_clear", [])[:2])] for r in top_bn]}})
    if oldest:
        secs.append({"heading": "Oldest overdue items", "table": {
            "columns": ITEM_COLS, "rows": [_item_row(it, oinfo, steps) for it in oldest]}})
    secs.append({"heading": "Definitions", "text": DEFS_TEXT})
    if failed:
        secs.append({"heading": "Not available", "text": "\n".join(failed[:8])})
    sheets = [("Pending by source", ["Source", "Pending", "Overdue"], src_rows),
              ("Weekly trend", ["Week of", "Due", "Done", "On time", "On-time %"],
               [[wl[i], t[1], t[2], t[3], t[4]] for i, t in enumerate(trend)]),
              ("Per person", cols, sc_tab["rows"]),
              ("Oldest overdue", ITEM_COLS, [_item_row(it, oinfo, steps) for it in oldest])]
    return data, secs, sheets, sc_tab


# ═══ 3. person 360 ══════════════════════════════════════════════════════════
def _one_person(scope, person):
    ins = _ins()
    codes, matched = ins.resolve_fuzzy(scope, person)
    info = ins.people(codes)
    names = {re.sub(r"\s+", " ", (info.get(c) or {}).get("name", c)).strip().lower() for c in codes}
    if len(names) > 1:
        raise tasks.ScopeError("Several people match: " + ", ".join(
            sorted({f"{(info.get(c) or {}).get('name', c)} ({c})" for c in codes})) + ". Give the full name or code.")
    return sorted(codes), (info.get(codes[0]) or {})


def _delegation_split(codes, a):
    lst = tasks._in_list(codes)
    late = "(d.second_complete_date IS NOT NULL OR d.final_complete_date > d.first_complete_date)"
    giver = f"UPPER(TRIM(d.created_by)) {_COLL} IN ({lst})"
    taker = f"UPPER(TRIM(d.emp_code)) {_COLL} IN ({lst})"
    rows = tasks._q(f"""
        SELECT CASE WHEN {giver} AND NOT ({taker}) THEN 'given' WHEN {taker} AND NOT ({giver}) THEN 'received'
                    ELSE 'self' END AS dir,
               COUNT(*) AS total, SUM(d.status = 'Complete') AS done,
               SUM(d.status = 'Complete' AND {late}) AS late,
               SUM(d.status NOT IN ('Complete','Cancel')) AS open_now
          FROM alcovedb_2024.delegation_tasks d
          JOIN (SELECT MAX(id) AS mid FROM alcovedb_2024.delegation_tasks GROUP BY task_id) L ON L.mid = d.id
         WHERE d.status <> 'Cancel' AND d.created_at >= '{a:%Y-%m-%d} 00:00:00' AND ({giver} OR {taker})
         GROUP BY dir""", limit=10)
    return {str(r.get("dir")): {k: _int(r.get(k)) for k in ("total", "done", "late", "open_now")} for r in rows}


def person(scope, who, weeks=12):
    ins, qual = _ins(), _qual()
    codes, me = _one_person(scope, who)
    name = me.get("name") or codes[0]
    failed = []
    wk = _weeks(weeks)
    a, b = wk[0], tasks.now().date()
    keys = [d.isoformat() for d in wk]
    wl = [f"{d:%d %b}" for d in wk]

    snap = ins.snapshot()
    failed += snap["failed"]
    items = ins._visible(scope, snap["items"], codes)
    over = sorted([it for it in items if it["days_over"] is not None], key=lambda it: -it["days_over"])
    by_src = _by_source(items)
    src_rows = [[s, v[0], v[1]] for s, v in sorted(by_src.items(), key=lambda kv: (-kv[1][1], -kv[1][0]))]

    bk, f = em_buckets(codes, a, b, "week")
    failed += f
    trend = _per_bucket(bk, keys)
    em_rows = []
    for i, (k, due, done, ont, pct) in enumerate(trend):
        delayed = done - ont
        em_rows.append([wl[i], qual.qc_week(wk[i])[1], due, done, due - done, delayed,
                        f"{-100 * (due - done) / due:.1f}%" if due else "-",
                        f"{-100 * delayed / done:.1f}%" if done else "-"])
    fy = qual.qc_fy_start(b).year
    manual = _safe(lambda: tasks._q(
        f"SELECT week_num, score, remarks FROM alcovedb_2024.em_report_score WHERE fy_year = {int(fy)} "
        f"AND UPPER(TRIM(emp_code)) {_COLL} IN ({tasks._in_list(codes)}) ORDER BY id", limit=60),
        "EM scores entered", failed, []) or []
    msc = {}
    for r in manual:
        mt = re.search(r"\d+", str(r.get("week_num") or ""))
        if mt:
            msc[f"Week - {int(mt.group())}"] = r.get("score")
    for row in em_rows:
        row.append("" if msc.get(row[1]) is None else f"{msc[row[1]]}")

    fms = _safe(lambda: ins.fms_completions(a, b), "FMS step completions", failed, None)
    fms_rows, fms_done, fms_ot = [], 0, 0
    if fms is not None:
        frows, ferr = fms
        failed += ferr
        agg = defaultdict(lambda: [0, 0])
        for r in frows:
            if r["doer"] in codes:
                agg[(ins._title_of(r["db"]), r["step"])][0] += r["n"]
                agg[(ins._title_of(r["db"]), r["step"])][1] += r["on_time"]
        steps = _safe(ins.fms_steps, "FMS steps", failed, {}) or {}
        for (t, s), (n, ot) in sorted(agg.items(), key=lambda kv: -kv[1][0]):
            fms_rows.append([t, s, n, ot, _fmt_pct(_pct(ot, n))])
            fms_done += n
            fms_ot += ot
    else:
        steps = {}

    q = _safe(lambda: qual.all_rows(a, b, set(codes)), "quality", failed, None)
    q_week, q_fms, q_ret = {}, {}, []
    if q is not None:
        qrows, qerr = q
        failed += qerr
        q_week = _quality_by(qrows, lambda r: r.get("week_label") or "")
        q_fms = _quality_by(qrows, lambda r: r.get("fms_name") or "-")
        q_ret = sorted([r for r in qrows if r.get("decision") == "No"],
                       key=lambda r: r.get("actual_time") or datetime.min, reverse=True)[:15]
    q_tot, q_n = sum(v[0] for v in q_fms.values()), sum(v[1] for v in q_fms.values())
    qw_labels = [qual.qc_week(d)[1] for d in wk]

    dl = _safe(lambda: _delegation_split(codes, a), "delegations given / received", failed, None)

    info = ins.people({c for it in over[:12] for c in it["doers"]})
    due = sum(t[1] for t in trend)
    ont = sum(t[3] for t in trend)
    findings = [f"Open now: {len(items)} items, {len(over)} overdue"
                + (f"; oldest {int(over[0]['days_over'])} days ({over[0]['source']})" if over else "") + "."]
    if due:
        findings.append(f"On time {_pct(ont, due):g}% of {due} Checklist / Delegation / Ticket items due in "
                        f"{len(wk)} weeks; done {sum(t[2] for t in trend)}.")
    if fms_done:
        findings.append(f"FMS steps completed: {fms_done}, {_pct(fms_ot, fms_done):g}% by the step's planned time.")
    if q_tot:
        findings.append(f"Quality: {q_n} returns of {q_tot} checked tasks ({qual.score_from(q_n, q_tot):.1f}%).")
    if dl:
        g, r = dl.get("given", {}), dl.get("received", {})
        findings.append(f"Delegations since {a:%d %b}: given {g.get('total', 0)} ({g.get('open_now', 0)} open), "
                        f"received {r.get('total', 0)} ({r.get('open_now', 0)} open).")
    data = {"person": name, "department": me.get("department") or None, "weeks": len(wk), "summary": findings,
            "open_now": len(items), "overdue_now": len(over),
            **({"sources_failed": failed[:8]} if failed else {})}

    secs = [{"heading": "Summary", "text": "\n".join(f"- {s}" for s in findings)},
            {"heading": "All open work by source", "charts": [{
                "type": "bar", "title": "Open / overdue now", "labels": [r[0] for r in src_rows[:12]],
                "series": [{"name": "Open", "values": [r[1] for r in src_rows[:12]]},
                           {"name": "Overdue", "values": [r[2] for r in src_rows[:12]]}]}],
             "table": {"columns": ["Source", "Open", "Overdue"], "rows": src_rows}},
            {"heading": "Completion and on-time trend", "charts": [
                {"type": "line", "title": "On-time % per week (a week with nothing due shows 0)", "labels": wl,
                 "series": [{"name": "On-time %", "values": [t[4] or 0 for t in trend]}]},
                {"type": "line", "title": "Done vs due per week", "labels": wl,
                 "series": [{"name": "Done", "values": [t[2] for t in trend]},
                            {"name": "Due", "values": [t[1] for t in trend]}]}]},
            {"heading": "EM history (Checklist, Delegation, Support Ticket)",
             "text": "WND % = -(pending / total), WND on-time % = -(delayed / done); 0 is best. A (-)Score entered "
                     "in the EM Report replaces both for that week.",
             "table": {"columns": ["Week of", "QC week", "Total", "Done", "Pending", "Delayed", "WND %",
                                   "WND on-time %", "(-)Score entered"], "rows": em_rows}}]
    if fms_rows:
        secs.append({"heading": "FMS steps completed", "table": {
            "columns": ["FMS", "Step", "Done", "On time", "On-time %"], "rows": fms_rows[:25]}})
    if q is not None:
        secs.append({"heading": "Quality returns", "charts": [{
            "type": "bar", "title": "Checked vs returned per QC week", "labels": qw_labels,
            "series": [{"name": "Checked", "values": [q_week.get(w, [0, 0])[0] for w in qw_labels]},
                       {"name": "Returns", "values": [q_week.get(w, [0, 0])[1] for w in qw_labels]}]}] if q_tot else [],
            "text": "" if q_tot else "No checked tasks in the period.",
            "table": {"columns": ["FMS", "Task #", "Step", "Week", "Date"],
                      "rows": [[r.get("fms_name"), r.get("task_id"), r.get("from_stage"), r.get("week_label"),
                                r["actual_time"].strftime("%d %b") if r.get("actual_time") else ""] for r in q_ret]}})
    secs.append({"heading": "Oldest open items", "table": {
        "columns": ITEM_COLS, "rows": [_item_row(it, info, steps) for it in over[:12]]}})
    if dl is not None:
        secs.append({"heading": f"Delegations given vs received (since {a:%d %b %Y})", "table": {
            "columns": ["", "Total", "Done", "Done late / revised", "Open now"],
            "rows": [[lab, dl.get(k, {}).get("total", 0), dl.get(k, {}).get("done", 0), dl.get(k, {}).get("late", 0),
                      dl.get(k, {}).get("open_now", 0)]
                     for k, lab in (("given", "Given to others"), ("received", "Received"), ("self", "Self-raised"))]}})
    secs.append({"heading": "Definitions", "text": DEFS_TEXT})
    if failed:
        secs.append({"heading": "Not available", "text": "\n".join(failed[:8])})
    sheets = [("Open by source", ["Source", "Open", "Overdue"], src_rows),
              ("EM history", ["Week of", "QC week", "Total", "Done", "Pending", "Delayed", "WND %", "WND on-time %",
                              "(-)Score entered"], em_rows),
              ("FMS steps", ["FMS", "Step", "Done", "On time", "On-time %"], fms_rows),
              ("Oldest open", ITEM_COLS, [_item_row(it, info, steps) for it in over[:200]])]
    return data, secs, sheets


# ═══ plug-in ═══════════════════════════════════════════════════════════════
def _can_dept(scope):
    return bool(scope.all_access or scope.is_hod)


_EXCEL = {"type": "boolean", "description": "Also attach the underlying tables as Excel."}
TOOLS = [
    {"name": "report_mis_pack", "who": "full",
     "description": "Monthly management MIS as a PDF with charts: executive summary (5 findings with numbers), "
                    "pending by FMS / source vs the last month end, overdue ageing, top bottleneck steps, on-time % "
                    "trend by department, quality returns by FMS, delegations and tickets opened vs closed, "
                    "needs-attention list. Default month: the last full month.",
     "input_schema": {"type": "object", "properties": {
         "month": {"type": "string", "description": "'last' (default), 'this', '2026-11' or 'Nov 2026'."},
         "excel": _EXCEL}, "additionalProperties": False}},
    {"name": "report_department", "who": _can_dept,
     "description": "Department report PDF with charts: active headcount, pending / overdue now by source, "
                    "weekly on-time % and completed trend, per-person table (due, done, on-time %, pending, oldest "
                    "overdue), top delays with likely causes, oldest overdue items. Full access: any department; "
                    "an HOD: their own team (optionally one department of it).",
     "input_schema": {"type": "object", "properties": {
         "department": {"type": "string", "description": "Department name (part is enough); HOD: omit or 'team'."},
         "weeks": {"type": "integer", "description": "Trend weeks, 4-26 (default 12)."},
         "excel": _EXCEL}, "additionalProperties": False}},
    {"name": "report_person", "who": "all",
     "description": "Person 360 PDF for reviews: all open work across sources, weekly completion and on-time "
                    "trend, EM history (WND %), FMS steps done, quality returns, oldest open items, delegations "
                    "given vs received. Only for people the asker may see.",
     "input_schema": {"type": "object", "properties": {
         "person": {"type": "string", "description": "Name or employee code; 'me' for the asker."},
         "weeks": {"type": "integer", "description": "Weeks back, 4-26 (default 12)."},
         "excel": _EXCEL}, "required": ["person"], "additionalProperties": False}},
]


def _finish(state, scope, data, title, subtitle, secs, sheets, fname, excel):
    import pdf_report
    pdf = pdf_report.build(title, subtitle, secs, prepared_for=scope.me.get("name", ""))
    data["pdf"] = "attached" if _attach(state, pdf, fname) else "not attached: 5 files already"
    if excel:
        data["excel"] = _excel(state, title, sheets, scope)
    data["reply_hint"] = "Give the summary lines briefly; the PDF has the charts and tables."
    return data


def run(scope, phone, name, args, state):
    if name == "report_mis_pack":
        data, secs, sheets = mis_pack(scope, args.get("month", ""))
        state["last_table"] = {"title": f"MIS {data['month']} pending by source", "columns": sheets[0][1],
                               "rows": sheets[0][2]}
        return _finish(state, scope, data, f"Management MIS - {data['month']}", f"Pending as of {data['as_of']}",
                       secs, sheets, f"MIS_{_slug(data['month'])}.pdf", args.get("excel"))
    if name == "report_department":
        data, secs, sheets, tab = department(scope, args.get("department", ""), args.get("weeks") or 12)
        if tab["rows"]:
            state["last_table"] = {"title": f"Department {data['department']}", **tab}
        return _finish(state, scope, data, f"Department report - {data['department']}",
                       f"{data['people']} people, last {data['weeks']} weeks", secs, sheets,
                       f"Department_{_slug(data['department'])}.pdf", args.get("excel"))
    if name == "report_person":
        data, secs, sheets = person(scope, args.get("person") or "me", args.get("weeks") or 12)
        return _finish(state, scope, data, f"Person review - {data['person']}",
                       f"{data['department'] or ''}, last {data['weeks']} weeks".strip(", "), secs, sheets,
                       f"Person_{_slug(data['person'])}.pdf", args.get("excel"))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}


# ── the monthly job ─────────────────────────────────────────────────────────
FLAG = "MIS_PACK_MONTHLY"


def _on():
    return (os.environ.get(FLAG, "0") or "0").strip().lower() in ("1", "true", "yes", "on")


def mis_when(now):
    return _on() and now.day == 1 and now.hour == 10


def mis_key(now):
    return now.strftime("%Y-%m")


def mis_run(now):
    """Last month's MIS PDF to every owner phone. Returns [(phone tail, result)]."""
    import pdf_report
    import whatsapp
    from features import owner_admin as oa
    if not _on():
        return []
    phones = oa.owner_phones()
    if not phones:
        log.warning("MIS pack: no owner phone (config.ADMIN_PHONES / OWNER_CODES)")
        return []
    sys_scope = tasks.Scope({"emp_code": "SYSTEM", "name": "Management", "aliases": []}, set(), all_access=True)
    y, m = _shift_month(now.year, now.month, -1)
    data, secs, _sheets = mis_pack(sys_scope, f"{y:04d}-{m:02d}", record_as=f"{y:04d}-{m:02d}")
    pdf = pdf_report.build(f"Management MIS - {data['month']}", f"Pending as of {data['as_of']}", secs,
                           prepared_for="Management")
    caption = f"Management MIS - {data['month']}\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(data["summary"], 1))
    out = []
    for to in phones:
        try:
            whatsapp.send_document(to, pdf, f"MIS_{_slug(data['month'])}.pdf", f"ea-mis-{y:04d}{m:02d}-{to[-10:]}",
                                   caption=caption[:1000])
            out.append((to[-4:], "sent"))
        except Exception as exc:  # noqa: BLE001 - one failed send must not stop the others
            log.warning("MIS pack to …%s failed: %s", to[-4:], exc)
            out.append((to[-4:], f"failed: {str(exc)[:80]}"))
    return out


_job = features.Job("mis_pack_monthly", mis_when, mis_run, key=mis_key)
_job.flag, _job.flag_default = FLAG, "0"          # read by features.owner_admin.job_flag
JOBS = [_job]
