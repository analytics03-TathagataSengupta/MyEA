"""
FMS step anomaly watch (Dec 2026): a step whose queue suddenly piles up.

Data: today's pending FMS steps from features.pc_desk._fetch_fms() (the Master
Pending dashboard's FMS fetcher, engine AND legacy schemas: APP.py
_pc_fetch_pending_db :31476), inactive-only doers dropped (pc_desk._inactive,
APP.py _pc_drop_inactive :31453), deadlines before 1 Apr 2026 dropped
(PC_MIN_DEADLINE), as features.insights.snapshot does.

Per step = (schema, current_stage):
  n  pending rows now
  w  average days past the deadline (0 for a row not yet due). The portal
     does not keep a readable "entered this step at" time over MCP (see
     pc_desk's note), so the wait is measured against the step's deadline.

Daily snapshots, compact: store "anomaly.snap.<YYYY-MM-DD>" = {"db|STEP": [n, w]},
kept BASELINE_DAYS + 7 days. Baseline for a step = mean over the snapshot days in
the 28 days before today (a day where the step is missing counts n = 0, w = 0);
at least MIN_DAYS (7) snapshot days are needed, else nothing is flagged.

Flag: n >= MIN_TASKS (5) AND (n >= 2 x baseline n  OR  w >= 2 x baseline w with
baseline w >= 0.5 day). Baseline n is floored at 1 (so a new step needs 5+).

Who is told (ANOMALY_ALERTS=1 only; default OFF):
  * the FMS's owners: the engine has no "owner" column on fms_definition
    (sql/fms_engine/01_schema.sql); per-FMS roles live in
    alcovedb_2024.fms_definition_access (07_access_roles.sql: viewer / raiser;
    12_superusers.sql adds 'superuser' = may act on any step and sees all
    tasks; fms_engine.py:2919 _load_access). The FMS's active superusers are
    its owners here; without one, its viewers (at most 3). Legacy (non-engine)
    FMS have no such table: only the bot owners hear about them.
  * the bot owners (config.OWNER_CODES; ADMIN_PHONES): one digest of all flags.
  One message per person a day (store "anomaly.sent.<date>"), at most
  ANOMALY_MAX (default 30) messages a day.

JOB anomaly_watch: daily from 11:00 (once a day). It records the day's snapshot
whenever it runs (so the baseline builds up even while alerts are off; the
owner can switch the job off), and sends only with ANOMALY_ALERTS=1.
Tool anomaly_today (full access): today's flags (live) against the baseline.
"""

import logging
import os
from datetime import timedelta

import features
import tasks

log = logging.getLogger("features.anomaly")

NAME = "anomaly"
SNAP = "anomaly.snap."
SENT = "anomaly.sent."
BASELINE_DAYS = 28
MIN_DAYS = 7
MIN_TASKS = 5
FACTOR = 2.0
MIN_BASE_WAIT = 0.5
MAX_VIEWERS = 3

PROMPT = ("- FMS anomalies (full access): anomaly_today lists FMS steps whose pending queue or wait is at "
          "least double their 4-week normal today.")

TOOLS = [
    {"name": "anomaly_today", "who": "full",
     "description": "FMS steps piling up today: pending count and average days past deadline per step "
                    "compared with the trailing 4-week daily baseline; flags steps at >= 2x baseline with "
                    ">= 5 tasks.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
]


def _pc():
    from features import pc_desk
    return pc_desk


def _flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _cap():
    try:
        return max(1, int(os.environ.get("ANOMALY_MAX", "30")))
    except ValueError:
        return 30


# ── today's numbers ─────────────────────────────────────────────────────────
def current(now=None):
    """{"db|STEP": [n, avg_days_over]} of every pending FMS step now, and the
    FMS groups that failed to read."""
    pc = _pc()
    t_now = (now or tasks.now()).replace(tzinfo=None)
    rows, failed = pc._fetch_fms()
    inactive = pc._inactive()
    acc = {}
    for r in rows:
        if not str(r.get("task_id") or "").strip():
            continue
        doers = {p.strip().upper() for p in str(r.get("doer_code") or "").split(",") if p.strip()}
        if doers and doers <= inactive:
            continue
        dl = pc._dt(r.get("planned_end_time")) or pc._dt(r.get("first_planned"))
        if dl and dl.date() < pc.PC_MIN_DEADLINE:
            continue
        stage = str(r.get("current_stage") or "").strip().upper() or "-"
        k = f"{r.get('source_db')}|{stage}"
        over = max(0.0, (t_now - dl).total_seconds() / 86400) if dl else 0.0
        a = acc.setdefault(k, [0, 0.0])
        a[0] += 1
        a[1] += over
    return {k: [n, round(s / n, 1)] for k, (n, s) in acc.items()}, failed


def save_snapshot(day, snap):
    import store
    store.put(SNAP + day.isoformat(), snap)
    store.delete(SNAP + (day - timedelta(days=BASELINE_DAYS + 7)).isoformat())


def baseline(day):
    """({"db|STEP": [mean n, mean w]}, days used) over the 28 days before `day`."""
    import store
    snaps = []
    for i in range(1, BASELINE_DAYS + 1):
        s = store.get(SNAP + (day - timedelta(days=i)).isoformat())
        if isinstance(s, dict):
            snaps.append(s)
    if not snaps:
        return {}, 0
    keys = {k for s in snaps for k in s}
    d = len(snaps)
    return ({k: [sum(s.get(k, [0, 0])[0] for s in snaps) / d,
                 sum(s.get(k, [0, 0])[1] for s in snaps) / d] for k in keys}, d)


def compare(today, base, days):
    if days < MIN_DAYS:
        return []
    out = []
    for k, (n, w) in today.items():
        if n < MIN_TASKS:
            continue
        bn, bw = base.get(k, [0.0, 0.0])
        why = []
        if n >= FACTOR * max(bn, 1.0):
            why.append("count")
        if bw >= MIN_BASE_WAIT and w >= FACTOR * bw:
            why.append("wait")
        if why:
            db, step = k.split("|", 1)
            out.append({"db": db, "step": step, "pending": n, "baseline_pending": round(bn, 1),
                        "avg_days_over": w, "baseline_days_over": round(bw, 1), "why": why,
                        "ratio": round(n / max(bn, 1.0), 1)})
    out.sort(key=lambda f: -f["ratio"])
    return out


# ── labels and owners (read only when something is flagged) ────────────────
def _labels(flags):
    from features import insights
    try:
        defs = {d["task_db"]: d["title"] for d in insights.fms_defs()}
        steps = insights.fms_steps()
    except tasks.mcp_client.NotConnected:
        raise
    except Exception:  # noqa: BLE001 - labels are cosmetic
        defs, steps = {}, {}
    for f in flags:
        f["fms"] = defs.get(f["db"]) or f["db"]
        f["engine"] = f["db"] in defs
        f["step_title"] = (steps.get((f["db"], f["step"])) or {}).get("title") or ""
    return flags


def fms_owners(dbs):
    """{task_db: [emp codes]}: active per-FMS superusers, else up to 3 viewers
    (alcovedb_2024.fms_definition_access)."""
    dbs = sorted({d for d in dbs if _pc()._IDENT.match(d or "")})
    if not dbs:
        return {}
    rows = tasks._q("SELECT d.task_db, UPPER(TRIM(a.emp_code)) AS code, a.role "
                    "FROM alcovedb_2024.fms_definition d JOIN alcovedb_2024.fms_definition_access a "
                    "ON a.fms_id = d.fms_id AND a.is_view = 1 AND a.role IN ('superuser', 'viewer') "
                    f"WHERE d.is_view = 1 AND d.task_db IN ({','.join(repr(d) for d in dbs)}) "
                    "ORDER BY d.task_db, a.role DESC, a.emp_code", limit=2000)
    inactive = _pc()._inactive()
    by = {}
    for r in rows:
        c = str(r.get("code") or "")
        if tasks._CODE_RE.match(c) and c not in inactive:
            by.setdefault(r["task_db"], {}).setdefault(r.get("role"), []).append(c)
    return {db: (roles.get("superuser") or roles.get("viewer", [])[:MAX_VIEWERS]) for db, roles in by.items()}


def _line(f):
    step = f["step"] + (f" {f['step_title']}" if f.get("step_title") else "")
    bits = [f"{f['pending']} pending (normal {f['baseline_pending']:g})"]
    if "wait" in f["why"] or f["avg_days_over"]:
        bits.append(f"avg {f['avg_days_over']:g} d past deadline (normal {f['baseline_days_over']:g})")
    return f"• *{f['fms']}* – {step}: " + ", ".join(bits)


def text_for(flags, day, owner=False):
    head = (f"⚠️ FMS steps piling up today ({day:%d %b}), vs the last 4 weeks:" if owner
            else f"⚠️ A step of your FMS is piling up today ({day:%d %b}), vs the last 4 weeks:")
    tail = ("\nAsk me 'anomaly today' for details." if owner
            else "\nPlease check with the step's doers. Ask me for that FMS's pending list for details.")
    return "\n".join([head] + [_line(f) for f in flags[:15]]
                     + ([f"…and {len(flags) - 15} more"] if len(flags) > 15 else [])) + tail


def _owner_targets():
    """[(key, wa)] of the bot owners: OWNER_CODES via Employee_Master, ADMIN_PHONES as is."""
    import actions
    import config
    out = []
    for c in sorted(config.OWNER_CODES):
        try:
            e = actions.employee(c)
        except ValueError:
            continue
        if e and e.get("wa"):
            out.append((c, e["wa"]))
    have = {w[-10:] for _, w in out}
    out += [(p, p) for p in sorted(config.ADMIN_PHONES) if p[-10:] not in have]
    return out


# ── job ─────────────────────────────────────────────────────────────────────
def watch_when(now):
    return now.hour >= 11


def watch_run(now):
    import actions
    import store
    import whatsapp
    day = now.date()
    today, failed = current(now)
    if failed:
        log.warning("anomaly watch: %d FMS group(s) not read", len(failed))
    base, days = baseline(day)
    save_snapshot(day, today)
    flags = compare(today, base, days)
    log.info("anomaly watch: %d steps, %d baseline days, %d flagged", len(today), days, len(flags))
    if not flags or not _flag("ANOMALY_ALERTS"):
        return 0
    _labels(flags)
    sent_key = SENT + day.isoformat()
    done = set(store.get(sent_key) or [])
    cap, n = _cap(), 0

    def send(key, wa, text):
        nonlocal n
        if key in done or n >= cap:
            return
        try:
            whatsapp.send_text(wa, text, f"ea-anomaly-{day:%Y%m%d}-{str(key)[-10:]}")
        except Exception as exc:  # noqa: BLE001
            log.warning("anomaly alert failed: %s", exc)
            return
        done.add(key)
        n += 1
        store.put(sent_key, sorted(done))

    owners = _owner_targets()
    for key, wa in owners:
        send(key, wa, text_for(flags, day, owner=True))
    owner_codes = {k for k, _ in owners}
    per = {}
    for db, codes in fms_owners([f["db"] for f in flags if f["engine"]]).items():
        for c in codes:
            if c not in owner_codes:
                per.setdefault(c, []).extend(f for f in flags if f["db"] == db)
    for c in sorted(per):
        if n >= cap:
            log.warning("anomaly watch: cap %d reached", cap)
            break
        e = actions.employee(c)
        if e and e.get("wa"):
            send(c, e["wa"], text_for(per[c], day))
    return n


# ── tool ────────────────────────────────────────────────────────────────────
def run(scope, phone, name, args, state):
    if name != "anomaly_today":
        raise tasks.ScopeError("Unknown tool.")
    if not scope.all_access:
        raise tasks.ScopeError("This needs full access.")
    now = tasks.now()
    today, failed = current(now)
    base, days = baseline(now.date())
    flags = _labels(compare(today, base, days))
    out = {"as_of": f"{now:%d %b %Y %H:%M}", "steps_pending": len(today), "baseline_days": days,
           "flags": [{k: f[k] for k in ("fms", "step", "step_title", "pending", "baseline_pending",
                                        "avg_days_over", "baseline_days_over", "why")} for f in flags[:40]],
           "rules": f"flag = >= {MIN_TASKS} pending AND (pending >= {FACTOR:g}x the 4-week daily mean, or avg "
                    f"days past deadline >= {FACTOR:g}x its mean when that mean >= {MIN_BASE_WAIT} d)",
           "alerts_on": _flag("ANOMALY_ALERTS")}
    if days < MIN_DAYS:
        out["note"] = (f"Only {days} day(s) of history so far; flags start after {MIN_DAYS} daily snapshots "
                       "(the anomaly_watch job records one a day from 11:00).")
    if failed:
        out["not_read"] = failed
    return out


ACTIONS = {}
JOBS = [features.Job("anomaly_watch", watch_when, watch_run)]
