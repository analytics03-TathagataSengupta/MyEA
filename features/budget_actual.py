"""
Budget vs Actual (read-only): what the portal's Consolidated Budget Actual
FMS can say about each project's budget-vs-actual report.

What exists (New Intrasite V2):
  * Menu "Consolidated Budget Actual" (APP.py:1794-1809): one FMS Engine
    workflow per project - ba_sangam, ba_triveni, ba_triveni_mall, ba_curve,
    ba_duets - each in ONE schema fms_ba_<project> (docs/FMS_BA_SINGLE_DB.md;
    APP.py:916-934, 2285-2420). A monthly schedule raises the month task
    ("BAS-Nov-26", project 'ALL'); it splits into stream children (project
    'A'..'H', steps P1A..P1H: construction actual, income, selling cost,
    salary, trial balance, flats, department-wise ...), then P3 "PREPARE
    BUDGET VS ACTUAL FOR PREVIOUS MONTH AND UPTO PREVIOUS MONTH", P4 check,
    P6 CTC, P9 cash flow, P10 inflow / outflow, P6A "UPDATE TO SHREE AKS"
    (sql/fms_engine/11_bas_sangam_main_publish.sql step titles).
  * The schemas hold only the workflow: tasks / task_updates / pc_updates
    with stage, doer, deadline, remark and attachment
    (sql/fms_engine/17_ba_duets_schema.sql: "No extra column: the old Duets
    rows carry nothing a report reads beyond these"). The budget, committed
    and actual FIGURES are in the report files attached at the prepare
    steps; no table stores them per budget head (live search_objects
    'budget' over all 102 readable schemas, 11-Dec-2026: only the BOQ /
    New Task Creation budget-head lists, no amounts per head). So the
    portal has no "budget / committed / actual" definitions to copy, and
    % used, remaining and the >= 90 % / over-budget flags cannot be
    computed from its data.

Owner decision (11-Dec-2026): read the amounts from those report files.
budget_vs_actual takes the spreadsheet (.xlsx / .xlsm) attachments of the
latest month's tasks / steps, then the month before (P3 "PREPARE BUDGET VS
ACTUAL" first, then the other PREPARE steps, then the P1x stream files; path
columns as attachments._files_in_row reads them), fetches them read-only
with attachments.fetch('intrasite', path) and parses them with openpyxl:
  * header row found by keywords in the first 30 rows (two-row / merged
    headers joined): label columns (particulars / head / account name /
    group ...) and amount columns by role - committed (committed, WO / PO
    value ...), budget (budget, approved, BOQ, sanction ...), actual (actual,
    spent, booked, expended, expense ...); variance / balance / % columns
    ignored; a cumulative ('upto', 'total') column beats a monthly one;
  * text numbers ('1,23,456', '(1,200)', '2.5 Cr', '5 L'), and the file's
    unit ('Rs in lakhs' / crore) -> rupees; total / sub-total rows skipped
    (grand total kept for reference); blank head cells carry the head down;
  * an ERP expense statement (no budget column: Particulars / Parent Group /
    Account Name, one amount column per cost centre - the Triveni Mall
    P1 files seen on S3) is read as actual only.
Definitions (the portal has none of its own; stated in every reply):
% used = actual / budget; remaining = budget - actual; uncommitted = budget
- committed; flags ">= 90% used" and "over budget" (actual > budget), and
"committed over budget". No file / no recognisable layout ->
figures_available false with the reason, and the files tried.

Who may use it (mirrors the engine dashboard /fms/ba_<project>): the bot's
full-access list, the All Access Admins FMS_VIEW_CANCEL_ONLY (APP.py:33201,
:33346), the engine's admins / designers (fms_access) and that FMS's
viewers / super users (fms_definition_access) - fms_engine.py:2975
fms_can_view_all, loaded like _load_access (:2929). Others (the 'involved'
rule, fms_engine.py:5989) see only their own steps, which the FMS pending
tools already show.
"""

import re
import time
from datetime import timedelta

import tasks

NAME = "budget_actual"
PROMPT = ("- Budget vs Actual (Sangam, Triveni, Triveni Mall, The Curve, Duets): budget_vs_actual reads budget / "
          "committed / actual per head from the Excel report attached in the Budget Actual FMS (% used, remaining, "
          "flags) and gives the report's status; budget_alerts lists flagged heads across projects. Always say "
          "which file / sheet / month the figures came from; when figures_available is false or 'actual_only', "
          "say why and never invent amounts or %.")

# APP.py:33201 FMS_VIEW_CANCEL_ONLY (All Access Admins)
FMS_VIEW_CANCEL_ONLY = frozenset({"AR000623", "AR000773", "AR000367", "AR002251", "AR002252",
                                  "AR001982", "AR002219"})
DONE = ("Completed", "Cancelled", "Done", "Returned", "Canceled", "Stopped")
# fms_key, schema, label (fms_menu_names.py MENU_LABELS), aliases (checked in order)
PROJECTS = [
    ("ba_triveni_mall", "fms_ba_triveni_mall", "Triveni Mall", ("triveni mall", "mall", "multiplex", "batm")),
    ("ba_sangam", "fms_ba_sangam", "Sangam", ("sangam", "bas")),
    ("ba_triveni", "fms_ba_triveni", "Triveni", ("triveni", "bat")),
    ("ba_curve", "fms_ba_curve", "The Curve", ("curve",)),
    ("ba_duets", "fms_ba_duets", "Alcove Duets", ("duets", "duet", "bad")),
]
FIGURES_NOTE = ("No database table holds budget / committed / actual amounts: they exist only in the Excel "
                "reports attached in the Budget Actual FMS, and no readable budget-vs-actual sheet was found in "
                "the last months' attachments (see each project's figures.why and files_tried).")
DEFINITIONS = ("% used = actual / budget; remaining = budget - actual; uncommitted = budget - committed; flagged "
               "at >= 90% used and when actual (or committed) is over budget. Amounts in rupees, converted from "
               "the file's unit (lakh / crore) when it states one. Figures are as typed in the attached report.")
MONTHS_SHOWN = 2
LOOKBACK_DAYS = 130

_cache = {}


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def _lit(s):
    return "'" + re.sub(r"[^A-Za-z0-9_]", "", str(s)) + "'"


def _mine(scope):
    return {str(c or "").strip().upper() for c in (scope.me.get("emp_code"), *scope.me.get("aliases", []))}


# ── access ──────────────────────────────────────────────────────────────────
def _engine_roles():
    """{fms_key: set(codes)} who may view all tasks, plus '*' for engine admins / designers."""
    def load():
        keys = ",".join(_lit(k) for k, *_ in PROJECTS)
        defs = tasks._q(f"SELECT fms_id, fms_key FROM alcovedb_2024.fms_definition WHERE fms_key IN ({keys})",
                        limit=20)
        out = {"*": {str(r.get("emp_code") or "").strip().upper() for r in tasks._q(
            "SELECT emp_code FROM alcovedb_2024.fms_access WHERE is_view = 1 AND role IN ('admin','designer')",
            limit=500)}}
        ids = {int(d["fms_id"]): d["fms_key"] for d in defs if d.get("fms_id")}
        if ids:
            for r in tasks._q("SELECT fms_id, emp_code FROM alcovedb_2024.fms_definition_access WHERE is_view = 1 "
                              f"AND role IN ('viewer','superuser') AND fms_id IN ({','.join(map(str, ids))})",
                              limit=1000):
                k = ids.get(int(r.get("fms_id") or 0))
                if k:
                    out.setdefault(k, set()).add(str(r.get("emp_code") or "").strip().upper())
        return out
    return _cached("roles", 120, load)


def can_view(scope, fms_key):
    if scope.all_access or _mine(scope) & FMS_VIEW_CANCEL_ONLY:
        return True
    try:
        roles = _engine_roles()
    except Exception:  # noqa: BLE001 - unreadable roles: only the fixed lists
        return False
    mine = _mine(scope)
    return bool(mine & roles.get("*", set()) or mine & roles.get(fms_key, set()))


def may_use(scope):
    return any(can_view(scope, k) for k, *_ in PROJECTS)


def _projects(project):
    p = re.sub(r"[^a-z ]", " ", str(project or "").lower()).strip()
    if not p or p in ("all", "every", "all projects"):
        return list(PROJECTS)
    for row in PROJECTS:
        if any(a in p for a in row[3]):
            return [row]
    raise tasks.ScopeError("Budget vs Actual runs for Sangam, Triveni, Triveni Mall, The Curve and Duets. "
                           "Which project?")


# ── reads ───────────────────────────────────────────────────────────────────
def _titles(fms_key):
    def load():
        rows = tasks._q("SELECT s.step_code, s.title FROM alcovedb_2024.fms_step s JOIN alcovedb_2024.fms_definition d "
                        "ON d.fms_id = s.fms_id AND s.version = d.current_version "
                        f"WHERE d.fms_key = {_lit(fms_key)} AND COALESCE(s.is_view,1) = 1", limit=100)
        return {(r.get("step_code") or "").strip(): re.sub(r"\s+", " ", (r.get("title") or "").strip())
                for r in rows}
    try:
        return _cached(f"titles:{fms_key}", 3600, load)
    except Exception:  # noqa: BLE001
        return {}


def _fmt(v):
    d = tasks._d(v)
    if not d:
        return None
    return d.strftime("%d %b %Y") if (d.hour, d.minute) == (0, 0) else d.strftime("%d %b %Y %H:%M")


def _dur(since):
    if not since:
        return None
    sec = int((tasks.now() - since).total_seconds())
    if sec < 0:
        return None
    d, h = sec // 86400, sec % 86400 // 3600
    return f"{d}d {h}h" if d else f"{h}h"


def _done(r):
    st, stage = (r.get("status") or "").strip(), (r.get("current_stage") or "").strip()
    return st in DONE or stage in ("STOP", "Completed", "Done")


# ── report files: which ones ────────────────────────────────────────────────
_SHEET_EXT = (".xlsx", ".xlsm")


def _paths(val):
    import attachments
    return [f["path"] for f in attachments._files_in_row({"attachment_path": val}) if f.get("path")]


def _file_rank(step, titles):
    """P3 (budget vs actual) first, then the other PREPARE steps, then the P1x streams."""
    t = (titles.get(step) or "").upper()
    if "BUDGET" in t and "ACTUAL" in t and t.startswith("PREPARE"):
        return 0
    if step.startswith("P3"):
        return 0
    if t.startswith("PREPARE"):
        return 1
    if step.startswith("P1"):
        return 2
    return 3


def _project_status(fms_key, db, label, head_words):
    titles = _titles(fms_key)
    since = tasks.now() - timedelta(days=LOOKBACK_DAYS)
    rows = tasks._q(
        "SELECT t.task_id, t.task_name, t.project, t.current_stage, t.status, t.planned_end_time, t.created_at, "
        "t.attachment_path, alcovedb_2024.emp_name(t.actual_emp_id) AS doer "
        f"FROM {db}.tasks t WHERE t.is_view = 1 AND t.created_at >= '{since:%Y-%m-%d %H:%M:%S}' "
        "ORDER BY t.task_id DESC", database=db, limit=200)
    months = {}
    for r in rows:
        m = (r.get("task_name") or "").strip() or f"task {r.get('task_id')}"
        months.setdefault(m, []).append(r)
    order = sorted(months, key=lambda m: max(tasks._d(x.get("created_at")) or since for x in months[m]),
                   reverse=True)[:MONTHS_SHOWN]
    now = tasks.now()
    prepare = {c for c, t in titles.items() if t.upper().startswith("PREPARE")}
    ids = [int(r["task_id"]) for m in order for r in months[m]]
    ups = []
    if ids:
        ups = tasks._q(
            "SELECT u.task_id, u.from_stage, u.actual_time, u.attachment_path "
            f"FROM {db}.task_updates u WHERE u.task_id IN ({','.join(map(str, ids))}) "
            "AND COALESCE(u.attachment_path,'') <> '' ORDER BY u.actual_time DESC", database=db, limit=150)
    out_months, files = [], []
    for mi, m in enumerate(order):
        items = months[m]
        streams, open_steps = [], []
        for r in sorted(items, key=lambda x: (x.get("project") or "", int(x["task_id"]))):
            stage = (r.get("current_stage") or "").strip()
            proj = (r.get("project") or "").strip()
            done = _done(r)
            if len(proj) == 1 and proj.isalpha():
                topic = titles.get(f"P1{proj}") or ""
                streams.append({"stream": proj, "head": topic[:90] or None,
                                "state": "In" if done else f"At {stage} {titles.get(stage, '')}".strip(),
                                **({} if done else {"with": r.get("doer")})})
            if not done:
                x = {"task_id": int(r["task_id"]), "part": "stream " + proj if len(proj) == 1 else "month report",
                     "step": f"{stage} {titles.get(stage, '')}".strip(), "with": r.get("doer")}
                p = tasks._d(r.get("planned_end_time"))
                if p:
                    x["deadline"] = _fmt(p)
                    if p < now:
                        x["overdue_by"] = _dur(p)
                open_steps.append({k: v for k, v in x.items() if v})
        mids = {int(r["task_id"]) for r in items}
        rep = []
        for u in ups:
            if int(u["task_id"]) not in mids:
                continue
            step = (u.get("from_stage") or "").strip()
            if step in prepare:
                rep.append({"step": f"{step} {titles.get(step, '')}".strip()[:90], "task_id": int(u["task_id"]),
                            "submitted": _fmt(u.get("actual_time")), "file_attached": True})
            for p in _paths(u.get("attachment_path")):
                files.append({"month": m, "month_rank": mi, "step": step, "task_id": int(u["task_id"]),
                              "path": p, "at": tasks._d(u.get("actual_time")), "rank": _file_rank(step, titles)})
        for r in items:                       # the raise form's own attachment
            for p in _paths(r.get("attachment_path")):
                files.append({"month": m, "month_rank": mi, "step": "raise", "task_id": int(r["task_id"]),
                              "path": p, "at": tasks._d(r.get("created_at")), "rank": 4})
        entry = {"month": m, "state": "Completed" if not open_steps else "In progress",
                 "streams_in": sum(1 for s in streams if s["state"] == "In"), "streams": streams,
                 "open_steps": open_steps, "overdue_steps": sum(1 for x in open_steps if x.get("overdue_by")),
                 "reports_submitted": rep}
        if head_words:
            entry["head_streams"] = [s for s in streams if s.get("head") and any(
                w in s["head"].upper() for w in head_words)]
        out_months.append(entry)
    seen, uniq = set(), []
    for f in sorted(files, key=lambda f: (f["month_rank"], f["rank"], -(f["at"].timestamp() if f["at"] else 0))):
        if f["path"] not in seen and f["path"].lower().endswith(_SHEET_EXT):
            seen.add(f["path"])
            uniq.append(f)
    return {"project": label, "fms": fms_key, "fms_db": db, "months": out_months, "_files": uniq,
            **({} if out_months else {"note": f"No Budget Actual task in the last {LOOKBACK_DAYS} days."})}


# ── report files: parsing ───────────────────────────────────────────────────
# Header words. Checked in this order per column: derived columns are ignored,
# then committed (so "WO value" is not read as budget), budget, actual.
_DERIVED = ("variance", "balance", "remaining", "saving", "excess", "diff", "%", "percent", "ratio")
_COMMITTED = ("committed", "commitment", "wo value", "po value", "wo amount", "po amount", "work order",
              "purchase order", "contracted", "ordered", "liability")
_BUDGET = ("budget", "approved", "boq", "sanction", "estimate", "planned", "projection")
_ACTUAL = ("actual", "spent", "booked", "expended", "expenditure", "expense", "incurred", "paid", "cost to date")
_LABEL = ("particular", "budget head", "head", "description", "account name", "account", "item", "category",
          "group", "nature", "sub head", "subhead", "ledger", "name")
_PREFER = ("upto", "up to", "cumulative", "till", "to date", "todate", "total", "ytd", "overall")
_AVOID = ("month", "current", "this period", "for the period", "monthly")
_TOTAL = re.compile(r"\b(grand\s*total|sub\s*-?\s*total|total)\b", re.I)
_UNIT = (("crore", 1e7), ("crores", 1e7), ("cr.", 1e7), ("lakh", 1e5), ("lakhs", 1e5), ("lacs", 1e5),
         ("lac", 1e5), ("in '000", 1e3), ("thousand", 1e3))
NEAR = 90.0
MAX_FILES_TRIED = 4
MAX_SHEET_ROWS = 3000


def _num(v):
    """A cell as a number: numbers, '1,23,456.50', '(1,200)', '₹ 5 L', '2.5 Cr', '-' = 0."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().lower()
    if not s:
        return None
    if s in ("-", "--", "nil", "0", "0.0"):
        return 0.0
    neg = s.startswith("(") and s.endswith(")") or s.startswith("-")
    mult = 1.0
    m = re.search(r"(cr|crore|crores|l|lakh|lakhs|lac|lacs)\.?\s*$", s)
    if m:
        mult = 1e7 if m.group(1).startswith("cr") else 1e5
        s = s[:m.start()]
    s = re.sub(r"(rs\.?|inr|₹|,|\s|\(|\)|-)", "", s)
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        return None
    f = float(s) * mult
    return -f if neg else f


def _text(v):
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


def _grid(ws):
    """Rows of cell values, merged ranges filled with their top-left value."""
    rows = [list(r) for r in ws.iter_rows(min_row=1, max_row=min(ws.max_row or 0, MAX_SHEET_ROWS),
                                          values_only=True)]
    for rng in getattr(ws, "merged_cells", None) and ws.merged_cells.ranges or []:
        r0, c0, r1, c1 = rng.min_row - 1, rng.min_col - 1, rng.max_row - 1, rng.max_col - 1
        if r0 >= len(rows):
            continue
        val = rows[r0][c0] if c0 < len(rows[r0]) else None
        for r in range(r0, min(r1, len(rows) - 1) + 1):
            for c in range(c0, c1 + 1):
                while len(rows[r]) <= c:
                    rows[r].append(None)
                if rows[r][c] in (None, ""):
                    rows[r][c] = val
    width = max((len(r) for r in rows), default=0)
    return [r + [None] * (width - len(r)) for r in rows]


def _role(text):
    t = text.lower()
    if not t or _is_label(t) or any(w in t for w in _DERIVED):
        return None
    for role, words in (("committed", _COMMITTED), ("budget", _BUDGET), ("actual", _ACTUAL)):
        if any(w in t for w in words):
            return role
    return None


def _is_label(text):
    """A label column header ('Budget Head', 'Particulars', 'Account Name'): label words win over amount
    words, so 'Budget Head' or 'Particulars Direct Expenses' is never an amount column."""
    t = text.lower()
    return bool(t) and any(re.search(r"(?<![a-z])" + re.escape(w), t) for w in _LABEL)


def _unit(rows, upto):
    blob = " ".join(_text(c).lower() for r in rows[:upto + 1] for c in r if c is not None)
    for word, mult in _UNIT:
        if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", blob):
            return word.rstrip("s."), mult
    return "rupees", 1.0


def _header(rows):
    """(row index, {col: header text}) of the best header row in the first 30."""
    best = None
    for i in range(min(30, len(rows))):
        if any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in rows[i]):
            if best is not None:
                break                         # the data has started below the header found
            continue                          # a header holds text, a data row holds amounts
        texts = {}
        for c, v in enumerate(rows[i]):
            above = _text(rows[i - 1][c]) if i > 0 and isinstance(rows[i - 1][c], str) else ""
            own = _text(v) if isinstance(v, str) else ""
            texts[c] = (above + " " + own).strip() if above and above != own else own
        labels = [c for c, t in texts.items() if _is_label(t)]
        roles = [c for c, t in texts.items() if _role(t)]
        score = (2 * len({_role(texts[c]) for c in roles}) + len(roles)) if roles else 0
        if labels:
            score += 1
        # '>=' only for the row right below: a two-row header reads best from its lower row
        lower_half = (best is not None and score == best[0] and i == best[1] + 1
                      and not any(_num(v) is not None for v in rows[i] if not isinstance(v, str)))
        if labels and (best is None or score > best[0] or lower_half):
            best = (score, i, texts)
    return (best[1], best[2]) if best else (None, {})


def _pick(cols, texts):
    """One column per role: prefer cumulative ('upto', 'total') over monthly."""
    def score(c):
        t = texts[c].lower()
        return (any(w in t for w in _PREFER), not any(w in t for w in _AVOID), -c)
    return max(cols, key=score) if cols else None


def parse_sheet(ws):
    """Figures of one sheet, or None when the layout is not recognisable."""
    rows = _grid(ws)
    hi, texts = _header(rows)
    if hi is None:
        return None
    data = rows[hi + 1:]
    label_cols = [c for c, t in texts.items() if _is_label(t)]
    first_num = None
    num_cols = []
    for c in range(len(texts)):
        if c in label_cols:
            continue
        vals = [_num(r[c]) for r in data if r[c] not in (None, "")]
        if vals and sum(v is not None for v in vals) >= max(1, 0.6 * len(vals)):
            num_cols.append(c)
    if not num_cols:
        return None
    first_num = min(num_cols)
    label_cols = [c for c in label_cols if c < first_num] or [c for c in range(first_num)
                                                               if any(isinstance(r[c], str) for r in data)]
    if not label_cols:
        return None
    by_role = {}
    for c in num_cols:
        rl = _role(texts.get(c, ""))
        if rl:
            by_role.setdefault(rl, []).append(c)
    pick = {rl: _pick(cs, texts) for rl, cs in by_role.items()}
    layout = "budget_vs_actual" if "budget" in pick and "actual" in pick else (
        "budget_only" if "budget" in pick else "actual_only" if "actual" in pick else None)
    actual_cols = [pick["actual"]] if "actual" in pick else []
    expense_statement = False
    if layout is None:
        # An expense statement (ERP export: Particulars / Parent Group / Account Name, one amount column per
        # cost centre): every amount column is actual spend.
        if not any(w in (ws.title + " " + " ".join(_text(c) for r in rows[:hi] for c in r)).lower()
                   for w in ("expense", "expenditure", "actual", "income")):
            return None
        expense_statement = True
        layout, actual_cols = "actual_only", [c for c in num_cols if not _role(texts.get(c, "")) and
                                              not any(w in texts.get(c, "").lower() for w in _DERIVED)]
    unit, mult = _unit(rows, hi)
    if len(label_cols) >= 3:
        head_c, sub_c = label_cols[-2], label_cols[-1]
    elif len(label_cols) == 2:
        head_c, sub_c = label_cols
    else:
        head_c, sub_c = label_cols[0], None

    def val(r, cols):
        vs = [_num(r[c]) for c in cols]
        vs = [v for v in vs if v is not None]
        return round(sum(vs) * mult, 2) if vs else None

    heads, order, grand, income_rows = {}, [], None, 0
    cur_head = None
    for r in data:
        labels = [_text(r[c]) for c in label_cols]
        if not any(labels):
            continue
        if expense_statement and re.search(r"\bincome|revenue|receipts?\b", labels[0] or "", re.I):
            income_rows += 1                   # an Income & Expense statement: income is not spend
            continue
        b = val(r, [pick["budget"]]) if "budget" in pick else None
        cm = val(r, [pick["committed"]]) if "committed" in pick else None
        a = val(r, actual_cols) if actual_cols else None
        if any(_TOTAL.search(x) for x in labels if x):
            if any(re.search(r"grand", x, re.I) for x in labels if x) or (
                    not _text(r[head_c]) and len(label_cols) == 1):
                grand = {"budget": b, "committed": cm, "actual": a}
            continue
        h = _text(r[head_c]) or cur_head
        s = _text(r[sub_c]) if sub_c is not None else ""
        if h and h != cur_head:
            cur_head = h
        if not h:
            continue
        if b is None and cm is None and a is None:
            continue                           # a section title row
        x = heads.get(h)
        if x is None:
            x = heads[h] = {"head": h, "budget": None, "committed": None, "actual": None, "sub_heads": [],
                            "_own": None}
            order.append(h)
        if s and s != h:
            x["sub_heads"].append({"sub_head": s, "budget": b, "committed": cm, "actual": a})
        else:
            x["_own"] = {"budget": b, "committed": cm, "actual": a}
    if not heads:
        return None
    out_heads = []
    for h in order:
        x = heads[h]
        own = x.pop("_own")
        for k in ("budget", "committed", "actual"):
            vals = [s[k] for s in x["sub_heads"] if s[k] is not None]
            x[k] = own[k] if own and own[k] is not None else (round(sum(vals), 2) if vals else None)
        out_heads.append(_judge(x))
        for s in x["sub_heads"]:
            _judge(s)
    hdr = {rl: texts.get(c) for rl, c in pick.items()}
    if layout == "actual_only" and "actual" not in pick:
        hdr["actual"] = " + ".join(texts.get(c) or f"col {c + 1}" for c in actual_cols)
    return {"sheet": ws.title, "layout": layout, "header_row": hi + 1, "unit_in_file": unit,
            "columns": hdr, "head_column": texts.get(head_c), "sub_head_column": texts.get(sub_c) if sub_c is not None
            else None, "period_in_file": next((_text(c) for r in rows[:hi] for c in r
                                               if isinstance(c, str) and re.search(r"\bfrom\b|\bupto\b|\bas on\b",
                                                                                   c, re.I)), None),
            "heads": out_heads, "grand_total": grand,
            **({"income_rows_left_out": income_rows} if income_rows else {})}


def _judge(x):
    """% used = actual / budget; remaining = budget - actual; flags at >= 90 % and > 100 %."""
    b, a, c = x.get("budget"), x.get("actual"), x.get("committed")
    if b:
        x["pct_used"] = round(100 * (a or 0) / b, 1) if a is not None else None
        x["remaining"] = round(b - (a or 0), 2)
        if c is not None:
            x["pct_committed"] = round(100 * c / b, 1)
            x["uncommitted"] = round(b - c, 2)
        flags = []
        if a is not None and a > b:
            flags.append("over budget")
        elif x.get("pct_used") is not None and x["pct_used"] >= NEAR:
            flags.append(">= 90% used")
        if c is not None and c > b:
            flags.append("committed over budget")
        if flags:
            x["flags"] = flags
    return x


def parse_workbook(data, name=""):
    """The best-recognised sheet of a workbook (budget vs actual beats budget- or actual-only)."""
    import io
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    best = None
    rank = {"budget_vs_actual": 3, "budget_only": 2, "actual_only": 1}
    for ws in wb.worksheets:
        try:
            p = parse_sheet(ws)
        except Exception:  # noqa: BLE001 - one odd sheet must not sink the file
            p = None
        if p and (best is None or (rank[p["layout"]], len(p["heads"])) > (rank[best["layout"]], len(best["heads"]))):
            best = p
    if best:
        best["file"] = name
    return best


def _parsed(path):
    """Parse one stored file (cached 6 h: stored file names carry a timestamp, so they never change)."""
    def load():
        import attachments
        data, fname, _ = attachments.fetch("intrasite", path)
        return parse_workbook(data, fname)
    return _cached(f"xl:{path}", 6 * 3600, load)


def _figures(st, head_words, level):
    """Figures for one project from its report files, best file first."""
    tried, best = [], None
    rank = {"budget_vs_actual": 3, "budget_only": 2, "actual_only": 1}
    for f in st.get("_files", [])[:MAX_FILES_TRIED]:
        name = f["path"].rsplit("/", 1)[-1]
        try:
            p = _parsed(f["path"])
        except Exception as e:  # noqa: BLE001
            tried.append({"file": name, "step": f["step"], "month": f["month"], "result": "could not be read"
                          + (": not found" if "not found" in str(e).lower() else "")})
            continue
        if not p:
            tried.append({"file": name, "step": f["step"], "month": f["month"], "result": "layout not recognised"})
            continue
        tried.append({"file": name, "step": f["step"], "month": f["month"], "result": p["layout"]})
        key = (rank[p["layout"]], -f["month_rank"])
        if best is None or key > best[0]:
            best = (key, dict(p, month=f["month"], step=f["step"], task_id=f["task_id"]))
        if p["layout"] == "budget_vs_actual":
            break
    if not best:
        why = (f"no live Budget Actual month task in the last {LOOKBACK_DAYS} days (cancelled months are not "
               "read, as the portal hides them)" if not st.get("months")
               else "no spreadsheet (.xlsx) is attached to the last months' Budget Actual steps" if not tried
               else "no attached spreadsheet has a recognisable budget / actual layout")
        return {"figures_available": False, "why": why, "files_tried": tried}
    best = best[1]
    best.pop("_mr", None)
    heads = best["heads"]
    if head_words:
        heads = [h for h in heads if any(w in (h["head"] + " " + " ".join(s["sub_head"] for s in h["sub_heads"]))
                                         .upper() for w in head_words)]
    if not str(level or "").lower().startswith("sub"):
        heads = [dict({k: v for k, v in h.items() if k != "sub_heads"}, sub_heads_count=len(h["sub_heads"]))
                 for h in heads]
    out = {"figures_available": True,
           "layout": best["layout"], "source": {k: best.get(k) for k in (
               "file", "sheet", "month", "step", "task_id", "header_row", "columns", "head_column",
               "sub_head_column", "unit_in_file", "period_in_file")},
           "amounts_in": "rupees (converted from the file's unit)" if best["unit_in_file"] != "rupees" else "rupees",
           "heads": heads[:80], "heads_not_listed": max(0, len(heads) - 80),
           "grand_total": best.get("grand_total"), "files_tried": tried}
    if best["layout"] == "actual_only":
        out["figures_available"] = "actual_only"
        out["why"] = ("The file has actual spend only (no budget column), so % used, remaining and the 90% / "
                      "over-budget flags cannot be worked out.")
    elif best["layout"] == "budget_only":
        out["figures_available"] = "budget_only"
        out["why"] = "The file has budget figures but no actual column: % used cannot be worked out."
    out["flagged"] = [{"head": h["head"], **{k: h.get(k) for k in ("budget", "actual", "pct_used", "remaining",
                                                                   "flags")}}
                      for h in best["heads"] if h.get("flags")]
    return out


def _guarded(scope, project):
    chosen = _projects(project)
    ok = [p for p in chosen if can_view(scope, p[0])]
    if not ok:
        raise tasks.ScopeError("The Budget Actual dashboards are shown to their FMS viewers, the FMS admins and "
                               "the All Access Admins only; you are not on that list for "
                               + ", ".join(p[2] for p in chosen) + ".")
    return ok, [p[2] for p in chosen if p not in ok]


def _read_project(fms_key, db, label, head_words, level, figures=True):
    try:
        st = _project_status(fms_key, db, label, head_words)
    except Exception as e:  # noqa: BLE001 - one unreadable schema should not hide the rest
        msg = str(e).lower()
        return {"project": label, "fms": fms_key,
                "error": "not readable from the bot's database login" if "access" in msg
                else "the database query limit was reached; try again in a few minutes"
                if "max_questions" in msg or "rate" in msg or "429" in msg else "could not be read just now"}
    if figures:
        try:
            st["figures"] = _figures(st, head_words, level)
        except ImportError:
            st["figures"] = {"figures_available": False, "why": "openpyxl is not installed on the bot server"}
    st.pop("_files", None)
    return st


def budget_vs_actual(scope, project="", head="", level=""):
    ok, hidden = _guarded(scope, project)
    head_words = [w for w in re.sub(r"[^A-Za-z ]", " ", str(head or "")).upper().split() if len(w) >= 3]
    projects = [_read_project(k, db, label, head_words, level) for k, db, label, _ in ok]
    any_fig = any((p.get("figures") or {}).get("figures_available") is True for p in projects)
    out = {"figures_available": any_fig, "projects": projects, "definitions": DEFINITIONS,
           "report_files": "To send a report file, call task_attachments(source='fms', fms_db=<fms_db>, "
                           "task_id=<task_id>) and then send_attachment.",
           "as_of": tasks.now().strftime("%d %b %Y %H:%M")}
    if not any_fig:
        out["why"] = FIGURES_NOTE
    if hidden:
        out["not_shown"] = f"Not on your Budget Actual dashboards: {', '.join(hidden)}."
    return out


def budget_alerts(scope, project=""):
    ok, hidden = _guarded(scope, project)
    alerts, flagged, no_fig = [], [], []
    for fms_key, db, label, _ in ok:
        st = _read_project(fms_key, db, label, [], "head")
        if st.get("error"):
            alerts.append({"project": label, "alert": "Budget Actual data could not be read just now."})
            continue
        fig = st.get("figures") or {}
        if fig.get("figures_available") is True:
            for h in fig.get("flagged", []):
                flagged.append({"project": label, "month": fig["source"]["month"], **h})
        else:
            no_fig.append({"project": label, "why": fig.get("why")})
        for i, m in enumerate(st["months"]):
            for x in m["open_steps"]:
                if x.get("overdue_by"):
                    alerts.append({"project": label, "month": m["month"], "alert": "Overdue step",
                                   **{k: x[k] for k in ("part", "step", "with", "overdue_by", "task_id") if x.get(k)}})
            if i > 0 and m["state"] != "Completed":
                alerts.append({"project": label, "month": m["month"],
                               "alert": "Earlier month's report still not finished"})
    flagged.sort(key=lambda h: -(h.get("pct_used") or 0))
    out = {"flagged_heads": flagged, "definitions": DEFINITIONS, "process_alerts": alerts,
           "count": len(flagged) + len(alerts), "as_of": tasks.now().strftime("%d %b %Y %H:%M")}
    if no_fig:
        out["no_figures_for"] = no_fig
    if hidden:
        out["not_shown"] = f"Not on your Budget Actual dashboards: {', '.join(hidden)}."
    return out


def _tables(out):
    cols = ["Project", "Month", "State", "Streams in", "Open step", "With", "Overdue by"]
    rows = []
    fcols = ["Project", "Head", "Budget", "Committed", "Actual", "% used", "Remaining", "Flags", "Source"]
    frows = []
    for p in out.get("projects", []):
        for m in p.get("months", []):
            for x in m["open_steps"] or [{}]:
                rows.append([p["project"], m["month"], m["state"], f"{m['streams_in']}/{len(m['streams'])}",
                             x.get("step", ""), x.get("with", ""), x.get("overdue_by", "")])
        fig = p.get("figures") or {}
        src = fig.get("source") or {}
        for h in fig.get("heads", []):
            frows.append([p["project"], h["head"], h.get("budget"), h.get("committed"), h.get("actual"),
                          h.get("pct_used"), h.get("remaining"), ", ".join(h.get("flags", [])),
                          f"{src.get('file')} / {src.get('sheet')}"])
    return (cols, rows), (fcols, frows)


def _attach(scope, state, out, fmt):
    files = state.setdefault("files", [])
    if len(files) >= 5:
        raise tasks.ScopeError("At most 5 files per answer.")
    (cols, rows), (fcols, frows) = _tables(out)
    if not rows and not frows:
        return {"file": None, "note": "Nothing to put in a file."}
    title = "Budget vs Actual"
    who = f"{scope.me.get('name', '')} ({scope.me.get('emp_code', '')})"
    stamp = tasks.now().strftime("%Y%m%d_%H%M")
    if fmt == "excel":
        from features import excel_export
        if not excel_export.available():
            return {"file": None, "note": "Excel needs openpyxl on the bot server; offer a PDF."}
        sheets = ([("Figures", fcols, frows)] if frows else []) + ([("Report status", cols, rows)] if rows else [])
        data = excel_export.build(title, sheets, prepared_for=who)
        files.append((data, f"Budget_vs_Actual_{stamp}.xlsx", excel_export.XLSX_MIME))
    else:
        import pdf_report
        secs = [{"heading": "Definitions", "text": DEFINITIONS}]
        if frows:
            secs.append({"heading": "Budget vs actual by head", "table": {"columns": fcols, "rows": frows}})
        else:
            secs.append({"heading": "Figures", "text": out.get("why") or "No figures."})
        if rows:
            secs.append({"heading": "Report status", "table": {"columns": cols, "rows": rows}})
        data = pdf_report.build(title, "Consolidated Budget Actual FMS", secs, prepared_for=who)
        files.append((data, f"Budget_vs_Actual_{stamp}.pdf", "application/pdf"))
    return {"file": files[-1][1], "note": "The file goes out with your reply; say so briefly."}


TOOLS = [
    {"name": "budget_vs_actual", "who": may_use,
     "description": "Budget vs Actual for Sangam, Triveni, Triveni Mall, The Curve, Duets. Reads the figures from "
                    "the Excel report attached in the Consolidated Budget Actual FMS (latest month, else the one "
                    "before): per budget head budget, committed, actual, % used, remaining, flags (>= 90% used, "
                    "over budget), and which file / sheet they came from; plus the report's workflow status. "
                    "When no file or no recognisable layout, figures_available is false with the reason: never "
                    "invent amounts. level=sub_head adds sub-heads. format=pdf|excel attaches the table.",
     "input_schema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "Sangam, Triveni, Triveni Mall, Curve, Duets or all"},
         "head": {"type": "string", "description": "Budget head the user asked about (e.g. salary, civil)"},
         "level": {"type": "string", "enum": ["head", "sub_head"]},
         "format": {"type": "string", "enum": ["none", "pdf", "excel"]}},
         "additionalProperties": False}},
    {"name": "budget_alerts", "who": may_use,
     "description": "Budget heads flagged across the Budget Actual projects (>= 90% used or over budget, from the "
                    "attached Excel reports), plus overdue report steps. Says which projects have no readable "
                    "figures.",
     "input_schema": {"type": "object", "properties": {"project": {"type": "string"}},
                      "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "budget_vs_actual":
        out = budget_vs_actual(scope, args.get("project", ""), args.get("head", ""), args.get("level", ""))
        fmt = (args.get("format") or "none").lower()
        if fmt in ("pdf", "excel"):
            out["attachment"] = _attach(scope, state, out, fmt)
        return out
    if name == "budget_alerts":
        return budget_alerts(scope, args.get("project", ""))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
