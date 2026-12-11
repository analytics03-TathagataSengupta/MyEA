"""
Work finder: "which task is ID 602?", "WO 362 status", "who cancelled #387?",
"where is the energy-meter work stuck?", "why is this task on X?", "please
delete task 587" (real questions, Dec 2026, that tracker.task_status handled
badly).

WHY THE OLD LOOKUP MISSED (tracker._find_fms, read-only diagnosis)
  * tasks._FMS_EXCLUDED leaves out new_labour_creation_fms,
    new_material_creation_fms and labour_material_modification_merge_db1/db2,
    although they are live FMS Engine schemas (fms_definition 15, 16, 30) and
    the portal's own Pending desk scans them (APP.py:29638 EXCLUDED_DBS does
    not list them). "Labour creation task id 190" could never be found; the
    hint then matched no schema, and the search fell back to every OTHER FMS.
  * A word before the number is read as a task-name label: "esti 597" ->
    name = 'ESTI-597' only, "cam 13" -> 'CAM-13' (no such label exists), and
    with an FMS hint the number is taken as task_id only, so "597" + "esti"
    gave BOQ task 597 instead of the Estimation tasks named ESTI-597.
  * Hints must match ALL their words inside one FMS title (guide.fms_catalog):
    "work order all project" (title says "WO") or "triveni cam" spelt
    differently found nothing, and with no narrowing a bare number matched
    more than 8 FMS -> "which FMS?" with no answer.
  * Cancelled tasks: only is_view = 0 -> "Cancelled", never who / when
    (alcovedb_2024.fms_task_cancellations, or the task_updates row).
Here every schema is searched by task_id OR a 'XXX-<n>' label, the hint only
RANKS (aliases: esti, cam, wo, labour, ...; project names; a person's name in
the task name), and the best match is shown in full.

SOURCES / RULES (New Intrasite V2)
  * Schemas: tasks._fms_columns() (the bot's discovery, APP.py:30408 rules)
    plus EXTRA_DBS below; the archived fms_con_* / fms_triveni_* / fms_curve_*
    copies stay out (APP.py:29672-29692: migrated, never counted twice).
  * Column roles: fms_engine.py:620 COLUMN_VARIANTS (pool emp_id/emp_code,
    actual doer actual_emp_id/_code, raiser created_emp_id/_code, submitter
    submit_emp_id/submit_id).
  * Doer rules: fms_engine.py:2302 fms_assignees (fixed, raiser, raiser_hod,
    step_doer, field, pool, round_robin, map = tracker_config.doer_maps,
    project = fms_step_project_doer rows / map); fms_submitters
    fms_engine.py:6147 (actual doer + pool + FMS super users + admins).
  * Cancel: FMS Engine route /fms/<key>/cancel (fms_engine.py:7458) for
    fms_can_cancel = engine admins (fms_access role 'admin',
    fms_engine.py:2982), remark AND attachment required (fms_engine.py:7469),
    fms_cancel (fms_engine.py:5403). Legacy route /fms/cancel_task
    (APP.py:33428) for FMS_VIEW_CANCEL_ONLY (APP.py:33201), attachment
    required, _fms_cancel_one (APP.py:33480). A step's doer may also end a
    task with a decision that counts as 'cancel' (fms_engine.py:2124 /
    3721) - that is an ordinary FMS submit (actions.prepare_fms_submit).
    Raisers have no cancel right of their own on the portal.

VISIBILITY (chosen to match the existing tools)
  * Summary (FMS, project, step, status, current doer, since, deadline, and
    for a cancelled task who cancelled it and when): anyone, as
    tracker.task_status ("anyone may ask the status of ANY task").
  * Details (pool, raiser, remarks, history, cancel reason): the engine's
    'involved' rule (fms_engine.py:5964 _list_tasks: doer / pool / raiser /
    HOD of the doer) or its view-all list (fms_can_view_all
    fms_engine.py:2974: admins, designers, the FMS's viewers / super users),
    FMS_VIEW_CANCEL_ONLY on the legacy screens, and the bot's full-access list.
"""

import json
import re
import time
from datetime import datetime, timedelta

import actions
import features
import tasks
import tracker

NAME = "work_finder"
PROMPT = ("- Work finder: a task NUMBER with or without words ('labour 190', 'esti 597', 'WO 362 all project', "
          "'triveni cam 13', 'Anurudha Mondal 602 kon FMS') -> finder_by_id (searches every FMS, tickets, MOM; "
          "pass the words as hint). Shows who cancelled a cancelled task. 'Where is <work> stuck / who has it' "
          "-> finder_search. 'Why is this task shown to / assigned to X' -> finder_explain_doer. 'Delete / cancel "
          "task N' -> finder_prepare_cancel (cancels only for those the portal allows, else a ticket to the FMS "
          "admin asking for it).")

# APP.py:33201 FMS_VIEW_CANCEL_ONLY (All Access Admins: see every FMS task, cancel on /fms/cancel_task)
FMS_VIEW_CANCEL_ONLY = {"AR000623", "AR000773", "AR000367", "AR002251", "AR002252", "AR001982", "AR002219"}
# Process Coordinators among them (APP.py:33206-33207): who a cancel request goes to by default.
PC_CANCEL_DESK = ("AR001982", "AR002219")

# Live FMS schemas tasks._FMS_EXCLUDED leaves out (the portal's Pending desk scans them).
EXTRA_DBS = ("new_labour_creation_fms", "new_material_creation_fms",
             "labour_material_modification_merge_db1", "labour_material_modification_merge_db2")

# fms_engine.py:620 COLUMN_VARIANTS (doer: tracker / tasks order, so both tools agree)
DOER_COLS = tasks._FMS_DOER_COLS
POOL_COLS = ("emp_id", "emp_code")
RAISER_COLS = ("created_emp_id", "created_emp_code")
SUBMIT_COLS = ("submit_emp_id", "submit_id")
NAME_COLS = ("task_name", "task_details", "task")
TEXT_COLS = ("task_name", "task_details", "remark", "task", "challenge_faced", "materials_name", "solver_remarks")
TERMINAL = ("completed", "complete", "done", "cancelled", "canceled", "cancel", "rejected", "stopped", "returned")

# Words people use for an FMS -> text found in its title / schema / fms_name.
ALIASES = {
    "esti": ("ESTIMATION", "ESTI-"), "estimation": ("ESTIMATION", "ESTI-"), "est": ("ESTIMATION", "ESTI-"),
    "boq": ("BOQ",), "cam": ("CAM",), "wo": ("WO ", "AMENDMENT"), "amendment": ("AMENDMENT",),
    "work order": ("WO ", "AMENDMENT"), "labour": ("LABOUR",), "labor": ("LABOUR",),
    "material": ("MATERIAL",), "new task": ("NEW TASK CREATION",), "task creation": ("NEW TASK CREATION",),
    "modification": ("MODIFICATION",), "merge": ("MERGE",), "petty": ("PETTY CASH",),
    "purchase": ("PURCHASE",), "po": ("PURCHASE",), "vendor": ("VENDOR",), "contractor": ("CONTRACTOR",),
    "recruitment": ("RECRUITMENT", "HRRECRUITMENT"), "exit": ("EXIT",), "joining": ("JOINING",),
    "budget": ("BUDGET",), "requisition": ("REQUISITION",), "help": ("HELP SLIP", "HELP_SLIP"),
    "emergency": ("EMERGENCY",), "milaap": ("MILAAP", "MILAP"), "milap": ("MILAAP", "MILAP"),
    "agreement": ("AGREEMENT",), "loan": ("HOME LOAN",), "booking": ("BOOKING",),
    "onboarding": ("ONBOARDING",), "visit": ("VISIT",), "walk": ("WALK",), "overhead": ("OVERHEAD",),
    "document": ("DOCUMENTS",), "documents": ("DOCUMENTS",), "handover": ("HANDED OVER", "HANDOVER"),
    "triveni": ("TRIVENI",), "sangam": ("SANGAM",), "duets": ("DUETS",), "duet": ("DUETS",),
    "curve": ("CURVE",), "mall": ("MALL",), "all project": ("ALL PROJECT",), "survey": ("SURVEY",),
    "process change": ("PROCESS CHANGE", "PROCESS_CHANGE"), "12bb": ("12BB",),
    "ticket": ("@ticket",), "st": ("@ticket",), "support": ("@ticket",), "mom": ("@mom",),
    "meeting": ("@mom",),
}
STOP = {"task", "tasks", "id", "no", "number", "status", "ka", "ki", "ke", "er", "kon", "konta", "fms", "bolo",
        "the", "of", "is", "what", "which", "where", "please", "pls", "sir", "kya", "hai", "ta", "ti", "new",
        "and", "or", "for", "to", "in", "a", "an", "kar", "do", "batao", "dekho", "plz", "project", "all"}

_TID = {"type": "string", "description": "The task number as the asker gave it, e.g. '602', 'ESTI-597', "
                                         "'ST-1234', 'DEL-20261203-0001'."}
TOOLS = [
    {"name": "finder_by_id",
     "description": "Find a task by its NUMBER in EVERY FMS (FMS Engine and legacy schemas), support tickets "
                    "and MOM, plus delegations by DEL- id. hint = the other words the asker used (FMS words like "
                    "labour, esti, WO, cam, petty cash; a project; a person's name): they rank the matches. "
                    "Returns the best match in full (FMS, project, step, status, who has it, since when, deadline; "
                    "for a cancelled task who cancelled it and when) and the other matches in short. Use this "
                    "for 'task id 190 status', 'which FMS is 602', 'who cancelled 387'.",
     "input_schema": {"type": "object", "properties": {
         "id": _TID, "hint": {"type": "string", "description": "Other words from the question (optional)."},
         "db": {"type": "string", "description": "FMS schema, when a previous answer gave it."}},
         "required": ["id"], "additionalProperties": False}},
    {"name": "finder_search",
     "description": "Search OPEN work by description words across every FMS (task name / details / remarks and "
                    "form answers), support tickets and delegations: where each match is stuck, since when, who "
                    "holds it, deadline. For 'where is the energy meter installation work in Triveni stuck and "
                    "who is responsible'. text: the key words; project: optional (Triveni, Sangam, Duets ...).",
     "input_schema": {"type": "object", "properties": {
         "text": {"type": "string"}, "project": {"type": "string"}},
         "required": ["text"], "additionalProperties": False}},
    {"name": "finder_explain_doer",
     "description": "Why a task sits with (or is shown to) a person: the FMS step's doer rule (fixed, raiser, "
                    "HOD of raiser, project-wise row, doer map, pool, round robin ...) with its source, and, if "
                    "person is given, why THAT person sees it (doer, pool, raiser, HOD of the doer, viewer / "
                    "admin list) or that they should not.",
     "input_schema": {"type": "object", "properties": {
         "id": _TID, "hint": {"type": "string"}, "db": {"type": "string"},
         "person": {"type": "string", "description": "Name or employee code (optional)."}},
         "required": ["id"], "additionalProperties": False}},
    {"name": "finder_prepare_cancel",
     "description": "The asker wants a task cancelled / deleted. If the portal lets the asker cancel it, proposes "
                    "the cancel (needs the reason, and for FMS the proof file sent on WhatsApp first, as on the "
                    "portal); if the step's doer can end it with a Cancel decision, proposes that; otherwise "
                    "proposes a support ticket to the FMS admin asking for the cancellation. Asker must say YES.",
     "input_schema": {"type": "object", "properties": {
         "id": _TID, "hint": {"type": "string"}, "db": {"type": "string"},
         "reason": {"type": "string"},
         "attach_last_file": {"type": "boolean", "description": "Attach the file the asker last sent."}},
         "required": ["id", "reason"], "additionalProperties": False}},
]


# ── small helpers ───────────────────────────────────────────────────────────
def _mine(scope):
    return sorted({scope.me["emp_code"], *scope.me.get("aliases", [])})


def _codes(v):
    return [c for c in (x.strip().upper() for x in re.split(r"[,;\s]+", str(v or ""))) if tasks._CODE_RE.match(c)]


def _lit(s):
    return "'" + re.sub(r"[^A-Za-z0-9 _\-/#.]", "", str(s)) + "'"


def _like(s, start="%", end="%"):
    """A LIKE pattern literal around sanitised text (_lit would drop the %)."""
    return "'" + start + re.sub(r"[^A-Za-z0-9 \-/#.]", "", str(s)) + end + "'"


def _pick(cols, names):
    return next((c for c in names if c in cols), None)


def _safe_db(db):
    db = (db or "").strip()
    if not tasks._SAFE_IDENT.match(db):
        raise tasks.ScopeError("That is not an FMS name I know.")
    return db


def _words(text):
    return [w for w in re.sub(r"[^a-z0-9 ]", " ", (text or "").lower()).split() if w]


def _parse_ref(ref):
    """(number or None, label prefix or '', raw upper). 'ESTI-597' / 'esti 597'
    -> (597, 'ESTI'); '602' -> (602, ''); 'ST-12' -> (12, 'ST')."""
    raw = re.sub(r"\s+", " ", (ref or "").strip()).upper()
    m = re.fullmatch(r"(?:([A-Z][A-Z0-9]{0,11})\s*[-_ /#]?\s*)?#?0*(\d{1,9})", raw)
    if not m:
        m2 = re.search(r"(\d{1,9})\s*$", raw)
        return (int(m2.group(1)) if m2 else None), "", raw
    label = m.group(1) or ""
    return int(m.group(2)), ("" if label.lower() in STOP else label), raw


# ── schemas and definitions ────────────────────────────────────────────────
_extra_cache = {"at": 0.0, "cols": {}}


def _extra_columns():
    """Columns of EXTRA_DBS' tasks tables (an hour's cache), read the way
    tasks._fms_columns reads the rest."""
    if time.time() - _extra_cache["at"] < 3600 and _extra_cache["cols"]:
        return _extra_cache["cols"]
    import config
    import db_direct
    import mcp_client
    out = {}
    if config.DATA_SOURCE != "mcp" and db_direct.configured():
        try:
            for r in db_direct.query("SELECT TABLE_SCHEMA AS s, COLUMN_NAME AS c FROM INFORMATION_SCHEMA.COLUMNS "
                                     "WHERE TABLE_NAME = 'tasks' AND TABLE_SCHEMA IN ("
                                     + ",".join(f"'{d}'" for d in EXTRA_DBS) + ")", limit=2000):
                out.setdefault(r["s"], set()).add(r.get("c"))
        except db_direct.DirectDBError:
            out = {}
    if not out:
        for db in EXTRA_DBS:
            try:
                d = mcp_client.call_tool("describe_table", {"database": db, "table": "tasks"}) or {}
                cols = {c.get("name") for c in d.get("columns", [])}
                if cols:
                    out[db] = cols
            except mcp_client.NotConnected:
                raise
            except Exception:  # noqa: BLE001 - one schema failing must not hide the rest
                continue
    _extra_cache.update(at=time.time(), cols=out)
    return out


def _columns():
    cols = dict(tasks._fms_columns())
    if any(d not in cols for d in EXTRA_DBS):    # tasks.py includes them since 11-Dec-2026
        for db, c in _extra_columns().items():
            cols.setdefault(db, c)
    return cols


_defs_cache = {"at": 0.0, "rows": []}


def _defs():
    """Every FMS Engine definition (10 minutes' cache)."""
    if time.time() - _defs_cache["at"] < 600 and _defs_cache["rows"]:
        return _defs_cache["rows"]
    rows = tasks._q("SELECT fms_id, fms_key, title, task_db, current_version, status FROM "
                    "alcovedb_2024.fms_definition WHERE is_view = 1", limit=400)
    _defs_cache.update(at=time.time(), rows=rows)
    return rows


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _defn_for(db, fms_name=""):
    """The engine definition of a row (schemas shared by several definitions,
    e.g. fms_boq_estimation_26, are told apart by the row's fms_name)."""
    defs = [d for d in _defs() if str(d.get("task_db") or "").lower() == db.lower()]
    if len(defs) > 1 and fms_name:
        fn = _norm(fms_name)
        best = [d for d in defs if _norm(d["title"]) == fn] or \
               [d for d in defs if _norm(d["title"]) in fn or fn in _norm(d["title"])]
        defs = best or defs
    return defs[0] if defs else None


# ── phase 1: where does this number exist? ─────────────────────────────────
def _id_branch(db, cols, num):
    if "task_id" not in cols:
        return None
    t = tasks._txt
    name = _pick(cols, NAME_COLS)
    ors = [f"`task_id` = {int(num)}"]
    if name:
        ors.append(f"UPPER(TRIM({t(f'`{name}`')})) LIKE {_like(f'-{int(num)}', end='')}")
    sel = lambda c: t(f"`{c}`") if c else "NULL"  # noqa: E731
    return (f"SELECT {t(repr(db))} AS db, {t('`task_id`')} AS task_id, {sel(name)} AS task, "
            f"{sel(_pick(cols, ('fms_name',)))} AS fms, {sel(_pick(cols, ('project',)))} AS project, "
            f"{sel(_pick(cols, ('status',)))} AS status, {sel(_pick(cols, ('current_stage',)))} AS stage, "
            f"{'`is_view`' if 'is_view' in cols else '1'} AS live "
            f"FROM `{db}`.`tasks` WHERE {' OR '.join(ors)}")


def _needles(hint_words, label):
    """[(word, needles)] for scoring."""
    out, text = [], " ".join(hint_words)
    for phrase in sorted((k for k in ALIASES if " " in k), key=len, reverse=True):
        if re.search(rf"\b{re.escape(phrase)}\b", text):
            out.append((phrase, ALIASES[phrase]))
            text = re.sub(rf"\b{re.escape(phrase)}\b", " ", text)
    for w in text.split():
        if w in ALIASES:
            out.append((w, ALIASES[w]))
        elif w not in STOP and len(w) >= 3 and not w.isdigit():
            out.append((w, (w.upper(),)))
    if label and label.lower() in ALIASES and all(w != label.lower() for w, _ in out):
        out.append((label.lower(), ALIASES[label.lower()]))
    return out


def _score(r, needles, num, labels):
    """(score, reasons) of one phase-1 row against the hint. labels: the
    words that may prefix the number in a task name ('ESTI' for ESTI-597)."""
    d = _defn_for(r["db"], r.get("fms")) if r.get("kind") == "FMS" else None
    title = (d or {}).get("title") or r.get("fms") or r["db"]
    # the schema name only when no definition names the FMS (fms_boq_estimation_26
    # holds BOQ tasks too: its name must not make them 'estimation')
    hay = " ".join(str(x or "") for x in (title, r.get("fms"), "" if d else r["db"].replace("_", " "),
                                          r.get("project"), r.get("task"))).upper()
    score, why = 0, []
    task = str(r.get("task") or "").strip().upper()
    if any(task == f"{lb}-{num}" for lb in labels):
        score, why = score + 5, why + [f"named {task}"]
    elif str(r.get("task_id")) == str(num):
        score += 1
    elif task.endswith(f"-{num}"):
        why.append(f"named {task}")
    for w, ns in needles:
        if any(n.startswith("@") for n in ns):
            if f"@{r.get('kind', '').lower()}" in ns:
                score, why = score + 2, why + [w]
        elif any(n in hay for n in ns):
            score, why = score + 2, why + [w]
    return score, why


def _tid_num(r):
    return int(r["task_id"]) if str(r.get("task_id")).isdigit() else 0


def _is_open(r):
    return str(r.get("live")) not in ("0", "False") and str(r.get("status") or "").strip().lower() not in TERMINAL


def _find(ref, hint="", db=""):
    """(rows best first, errors): every task the reference can mean."""
    num, label, raw = _parse_ref(ref)
    up = raw.replace(" ", "")
    if up.startswith("DEL-") or re.fullmatch(r"T\d{6}", up):
        found = tracker._delegation(up)
        return ([{"kind": "Delegation", "db": "delegation_tasks", "task_id": up, "task": found[0].get("task"),
                  "status": found[0].get("status"), "live": 1, "_found": found, "_score": 9, "_why": []}]
                if found else []), []
    if num is None:
        raise tasks.ScopeError("Give the task number, e.g. 190, ESTI-597, ST-1234 or DEL-20261203-0001.")
    hint_words = _words(hint) + [w for w in _words(raw) if not w.isdigit()]
    needles = _needles(hint_words, label)
    labels = {label} | {w.upper() for w in hint_words if w not in STOP} - {""}
    if labels & {"ESTI", "EST", "ESTIMATION"}:
        labels.add("ESTI")
    rows, errors = [], []
    if label in ("ST", "TICKET", "MOM"):
        pass
    elif db:
        cols = _columns().get(_safe_db(db))
        if not cols:
            raise tasks.ScopeError(f"No FMS '{db}'.")
        b = _id_branch(db, cols, num)
        rows, errors = tracker._union([b] if b else [])
    else:
        cols_by_db = _columns()
        branches = [b for d in sorted(cols_by_db) if (b := _id_branch(d, cols_by_db[d], num))]
        rows, errors = tracker._union(branches, limit=200)
    for r in rows:
        r["kind"] = "FMS"
    if not db:
        if label in ("", "ST", "TICKET"):
            t = tracker._ticket(num)
            if t:
                rows.append({"kind": "Ticket", "db": "support_tickets", "task_id": num, "task": t[0].get("task"),
                             "status": t[0].get("status"), "live": 1, "_found": t})
        if label in ("", "MOM"):
            try:
                m = tracker._mom(num)
            except Exception:  # noqa: BLE001 - MOM is an extra source here
                m = None
            if m:
                rows.append({"kind": "MOM", "db": "mom", "task_id": num, "task": m[0].get("task"),
                             "status": m[0].get("status"), "live": 1, "_found": m})
    for r in rows:
        r["_score"], r["_why"] = _score(r, needles, num, labels)
    named = [r for r in rows if any(str(r.get("task") or "").strip().upper() == f"{lb}-{num}" for lb in labels)]
    if named:
        # 'ESTI-597': the rows named so are what was meant; other rows only if the words point at them
        rows = named + [r for r in rows if r not in named and r["_score"] >= 3]
    rows.sort(key=lambda r: (-r["_score"], not _is_open(r), -_tid_num(r)))
    return rows, errors


def _one(ref, hint="", db=""):
    """Exactly one task for an action, or a ScopeError listing the candidates."""
    rows, _ = _find(ref, hint, db)
    if not rows:
        raise tasks.ScopeError(f"No task {ref} found in any FMS, ticket or MOM.")
    top = [r for r in rows if r["_score"] == rows[0]["_score"]]
    if len(top) > 1:
        raise tasks.ScopeError("More than one task has that number: " + "; ".join(
            f"{_title_of(r)} #{r['task_id']} ({r.get('project') or '-'}, db {r['db']})" for r in top[:8])
            + ". Say which FMS (or give db).")
    return rows[0]


def _title_of(r):
    if r.get("kind") != "FMS":
        return {"Ticket": "Support ticket", "MOM": "MOM", "Delegation": "Delegation"}.get(r.get("kind"), r["db"])
    d = _defn_for(r["db"], r.get("fms"))
    return (d or {}).get("title") or r.get("fms") or r["db"]


# ── phase 2: the full row, details, visibility ────────────────────────────
def _full_row(db, task_id):
    cols = _columns().get(db) or set()
    c = lambda names: f"`{x}`" if (x := _pick(cols, names)) else "NULL"  # noqa: E731
    sel = (f"SELECT '{db}' AS db, {c(('fms_name',))} AS fms, `task_id` AS task_id, {c(NAME_COLS)} AS task, "
           f"{c(('task_details',))} AS details, {c(('current_stage',))} AS stage, {c(('status',))} AS status, "
           f"{c(('planned_end_time',))} AS planned, {c(('project',))} AS project, {c(DOER_COLS)} AS doer, "
           f"{c(POOL_COLS)} AS pool, {c(RAISER_COLS)} AS raiser, {c(('created_at',))} AS created, "
           f"{c(('actual_time', 'submit_time'))} AS moved, {c(('remark',))} AS remark, "
           f"{'`is_view`' if 'is_view' in cols else '1'} AS live "
           f"FROM `{db}`.`tasks` WHERE `task_id` = {int(task_id)}")
    rows = tasks._q(sel, database=db, limit=1)
    return rows[0] if rows else None


def _view_all(scope, defn, db):
    """fms_can_view_all (fms_engine.py:2974) for an engine FMS; the portal's
    see-everything list (APP.py:33347) for a legacy one; plus full access."""
    mine = set(_mine(scope))
    if scope.all_access or mine & FMS_VIEW_CANCEL_ONLY:
        return True
    lst = tasks._in_list(sorted(mine))
    sql = ("SELECT 1 AS ok FROM alcovedb_2024.fms_access WHERE is_view = 1 "
           f"AND UPPER(TRIM(emp_code)) IN ({lst}) AND role IN ('admin','designer')")
    if defn:
        sql += (" UNION ALL SELECT 1 FROM alcovedb_2024.fms_definition_access WHERE is_view = 1 "
                f"AND fms_id = {int(defn['fms_id'])} AND UPPER(TRIM(emp_code)) IN ({lst}) "
                "AND role IN ('viewer','superuser')")
    return bool(tasks._q(sql, limit=1))


def _hod_of(code):
    if not code:
        return ""
    rows = tasks._q("SELECT HOD_ID FROM alcovedb_2024.Employee_Master "
                    f"WHERE Emp_Code = '{tasks._code(code)}'", limit=1)
    return (_codes(rows[0].get("HOD_ID")) or [""])[0] if rows else ""


def _involved(scope, row):
    """fms_engine.py:5989-6004 'involved': doer, pool, raiser or HOD of the doer."""
    mine = set(_mine(scope))
    doer = (_codes(row.get("doer")) or [""])[0]
    people = {doer, *_codes(row.get("raiser")), *_codes(row.get("pool"))} - {""}
    if mine & people:
        return True
    return bool(doer) and _hod_of(doer) in mine


def _history(db, task_id, n=8):
    try:
        rows = tasks._q(f"SELECT * FROM `{db}`.`task_updates` WHERE task_id = {int(task_id)} "
                        "ORDER BY actual_time DESC", database=db, limit=n)
    except Exception:  # noqa: BLE001 - not every FMS keeps task_updates
        return []
    out = []
    for h in rows:
        by = next((h.get(c) for c in SUBMIT_COLS + ("actual_emp_id", "actual_emp_code", "emp_id")
                   if h.get(c)), "")
        out.append({"from": h.get("from_stage"), "to": h.get("to_stage"), "decision": h.get("decision"),
                    "remark": h.get("remark"), "at": h.get("actual_time"), "by": str(by or "").strip()})
    return out


def _who(code_or_word, names):
    c = str(code_or_word or "").strip()
    if not c:
        return None
    if c.lower() == "admin":
        return "the portal's 'admin' login (cancelled directly on the portal / database, no person recorded)"
    if c.upper() == "SYSTEM":
        return "the system (automatic)"
    return names.get(c.upper(), c)


def _cancel_info(db, task_id, hist):
    """Who cancelled (or last acted on) the task and when: the
    fms_task_cancellations row both cancel paths write (APP.py:33480,
    fms_engine.py:3636), else the task_updates trail."""
    rows = tasks._q("SELECT cancelled_by, cancelled_by_emp_code, cancelled_at, remark, prev_stage, prev_status "
                    "FROM alcovedb_2024.fms_task_cancellations WHERE is_view = 1 "
                    f"AND source_db = {_lit(db)} AND task_id = {_lit(str(task_id))} ORDER BY id DESC", limit=1)
    if rows:
        r = rows[0]
        return {"by": (r.get("cancelled_by_emp_code") or r.get("cancelled_by") or "").strip(),
                "at": r.get("cancelled_at"), "remark": r.get("remark"), "at_step": r.get("prev_stage"),
                "source": "cancellation log"}
    for h in hist:
        if "cancel" in f"{h.get('to')} {h.get('decision')}".lower():
            return {"by": h["by"], "at": h["at"], "remark": h.get("remark"), "at_step": h.get("from"),
                    "source": "task history"}
    if hist:
        h = hist[0]
        return {"by": h["by"], "at": h["at"], "remark": h.get("remark"), "at_step": h.get("to"),
                "source": "no cancel record; this is the last action on the task", "last_action_only": True}
    return None


def _fms_card(scope, db, task_id, why=None):
    row = _full_row(db, task_id)
    if not row:
        return None
    out = tracker._fms_detail(dict(row), scope)
    defn = _defn_for(db, row.get("fms"))
    out["db"] = db
    if why:
        out["matched_on"] = ", ".join(why)
    detail_ok = _involved(scope, row) or _view_all(scope, defn, db)
    status = str(out.get("status") or "").lower()
    stopped = str(row.get("live")) in ("0", "False") or status in ("cancelled", "canceled", "cancel", "stopped") \
        or str(row.get("stage") or "").strip().upper() == "STOP" and status != "completed"
    hist = _history(db, task_id) if (stopped or detail_ok) else []
    codes = {*_codes(row.get("raiser")), *_codes(row.get("pool")), *(h["by"].upper() for h in hist)}
    ci = _cancel_info(db, task_id, hist) if stopped else None
    if ci:
        codes.add(str(ci.get("by") or "").upper())
    names = tasks.names_for(sorted(c for c in codes if tasks._CODE_RE.match(c)))
    if ci:
        key = "last_action" if ci.get("last_action_only") else "cancelled"
        out[key] = {"by": _who(ci["by"], names), "at": tracker._fmt(tracker._dt(ci["at"])),
                    **({"at_step": ci["at_step"]} if ci.get("at_step") else {}),
                    "source": ci["source"]}
        if detail_ok and ci.get("remark"):
            out[key]["reason"] = ci["remark"]
    if detail_ok:
        if row.get("raiser"):
            out["raised_by"] = ", ".join(names.get(c, c) for c in _codes(row["raiser"]))
        pool = [c for c in _codes(row.get("pool")) if c not in _codes(row.get("doer"))]
        if pool and "with" in out:
            out["also_can_act"] = ", ".join(names.get(c, c) for c in pool)
        out["history"] = [{**h, "by": _who(h["by"], names), "at": tracker._fmt(tracker._dt(h["at"]))}
                          for h in hist[:6]]
    else:
        out["details"] = "Summary only: you are not this task's doer, raiser, pool member or the doer's HOD."
    out.pop("can_submit", None)
    return out


def _card(scope, r):
    if r.get("_found"):
        out, owner = r["_found"]
        out = dict(out)
        if out.get("kind") == "Delegation" and str(out.get("status")) in ("Cancel", "C"):
            # APP.py:17052 (and actions._exec_cancel): a cancel writes the canceller
            # into created_by and stamps updated_at
            d = tasks._q("SELECT created_by, updated_at FROM alcovedb_2024.delegation_tasks "
                         f"WHERE task_id = {_lit(out['task_id'])} ORDER BY id DESC", limit=1)
            if d:
                out.pop("given_by", None)
                out["cancelled"] = {"by": tasks.names_for(_codes(d[0].get("created_by"))).get(
                    str(d[0].get("created_by") or "").strip().upper(), d[0].get("created_by")),
                    "at": tracker._fmt(tracker._dt(d[0].get("updated_at"))), "source": "delegation row"}
        return out
    return _fms_card(scope, r["db"], r["task_id"], r.get("_why"))


def _short(r):
    return {"kind": r["kind"], "fms": _title_of(r), "db": r["db"], "task_id": r["task_id"],
            "task": (str(r.get("task") or "")[:100]) or None, "project": r.get("project") or None,
            "status": "Cancelled" if str(r.get("live")) in ("0", "False") else (r.get("status") or None),
            "step": r.get("stage") or None, **({"matched_on": ", ".join(r["_why"])} if r.get("_why") else {})}


def by_id(scope, ref, hint="", db=""):
    rows, errors = _find(ref, hint, db)
    if not rows:
        return {"found": 0, "note": f"No task {ref} in any FMS, support ticket or MOM."
                + (" Some FMS could not be searched." if errors else "")}
    best = rows[0]["_score"]
    top = [r for r in rows if r["_score"] == best]
    # Full cards only when the number (+ words) points at one to three tasks.
    top = top if len(top) <= 3 else []
    cards = [c for c in (_card(scope, r) for r in top) if c]
    rest = [_short(r) for r in rows if r not in top][:15]
    out = {"found": len(rows), "best": cards, "other_matches": rest}
    if not top:
        out["note"] = ("Many FMS have a task with this number and the asker's words did not settle it: list the "
                       "FMS / projects and ask which one (then call again with hint or db).")
    elif len(top) > 1:
        out["note"] = "More than one task fits equally; show them and say which is which."
    if errors:
        out["sources_failed"] = errors[:3]
    return out


# ── 3. keyword search across open work ─────────────────────────────────────
def _search_words(text):
    ws = [w for w in _words(text) if len(w) >= 3 and w not in STOP and w not in (
        "where", "stuck", "since", "when", "who", "responsible", "person", "work", "happen", "this", "that",
        "kaha", "kothay", "atke", "atka", "hai", "ache", "kar")]
    return ws[:5]


def _search_branch(db, cols, words, project):
    if "task_id" not in cols:
        return None
    t = tasks._txt
    txt = [c for c in TEXT_COLS if c in cols]
    if not txt:
        return None
    hay = "CONCAT_WS(' ', " + ", ".join(t(f"`{c}`") for c in txt) + ")"
    where = [f"{hay} LIKE {_like(w)}" for w in words]
    if "is_view" in cols:
        where.append("`is_view` = 1")
    if "status" in cols:
        where.append("LOWER(COALESCE(`status`,'')) NOT IN (" + ",".join(f"'{s}'" for s in TERMINAL) + ")")
    if "current_stage" in cols:
        where.append("UPPER(TRIM(COALESCE(`current_stage`,''))) NOT IN ('STOP','DONE','COMPLETED')")
    if project:
        if "project" not in cols:
            return None
        where.append(f"{t('`project`')} LIKE {_like(project)}")
    c = lambda names: t(f"`{x}`") if (x := _pick(cols, names)) else "NULL"  # noqa: E731
    p = lambda names: f"`{x}`" if (x := _pick(cols, names)) else "NULL"  # noqa: E731
    return (f"SELECT {t(repr(db))} AS db, {c(('fms_name',))} AS fms, {t('`task_id`')} AS task_id, "
            f"{c(NAME_COLS)} AS task, {c(('task_details',))} AS details, {c(('current_stage',))} AS stage, "
            f"{c(('project',))} AS project, {c(DOER_COLS)} AS doer, {p(('planned_end_time',))} AS planned, "
            f"COALESCE({p(('actual_time', 'submit_time'))}, {p(('created_at',))}) AS since "
            f"FROM `{db}`.`tasks` WHERE {' AND '.join(where)}")


def search(scope, text, project=""):
    words = _search_words(text)
    if not words:
        raise tasks.ScopeError("Give a few words that describe the work (e.g. 'energy meter installation').")
    proj = " ".join(re.sub(r"[^A-Za-z0-9 ]", " ", project or "").split())[:40]
    out = _search_once(words, proj)
    if not out["found"] and len(words) > 2:
        out = _search_once(words[:2], proj)          # fewer words: "energy meter"
        out["note"] += f" Nothing matched all of {', '.join(words)}; these match {', '.join(words[:2])}."
    return out


def _search_once(words, proj):
    cols_by_db = _columns()
    branches = [b for d in sorted(cols_by_db) if (b := _search_branch(d, cols_by_db[d], words, proj))]
    rows, errors = tracker._union(branches, limit=100)
    # Engine form answers (descriptions live there for e.g. New Task Creation)
    seen = {(r["db"], str(r["task_id"])) for r in rows}
    try:
        vals = tasks._q("SELECT DISTINCT task_db, task_id FROM alcovedb_2024.fms_task_value WHERE is_view = 1 AND "
                        + " AND ".join(f"value LIKE {_like(w)}" for w in words)
                        + " ORDER BY task_id DESC", limit=40)
    except Exception as exc:  # noqa: BLE001
        vals, errors = [], errors + [str(exc)[:160]]
    by_db = {}
    for v in vals:
        d = str(v.get("task_db") or "")
        if d in cols_by_db and (d, str(v["task_id"])) not in seen and str(v["task_id"]).isdigit():
            by_db.setdefault(d, []).append(int(v["task_id"]))
    for d, ids in list(by_db.items())[:6]:
        b = _search_branch(d, cols_by_db[d], [], proj)
        if b:
            try:
                rows += tasks._q(b + f" AND `task_id` IN ({','.join(str(i) for i in ids[:30])})", database=d, limit=30)
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc)[:160])
    like = " AND ".join(f"task_name LIKE {_like(w)}" for w in words)
    # due dates as the EM Report reads them (tasks._ST_PLAN / _DELEG_PLAN); a
    # delegation's latest row per task_id, as tasks._delegation
    tickets = tasks._q(f"SELECT s.id, s.task_name, s.status, s.solver_emp_code AS doer, s.submitted_date AS since, "
                       f"{tasks._ST_PLAN} AS planned FROM alcovedb_2024.support_tickets s "
                       f"WHERE s.status IN ('Pending','Revision','Re-Open') AND {like} ORDER BY s.id DESC", limit=20)
    delegs = tasks._q(f"SELECT d.task_id, d.task_name, d.status, d.emp_code AS doer, d.created_at AS since, "
                      f"{tasks._DELEG_PLAN} AS planned FROM alcovedb_2024.delegation_tasks d "
                      "JOIN (SELECT MAX(id) AS mid FROM alcovedb_2024.delegation_tasks "
                      f"WHERE {like} GROUP BY task_id) L ON L.mid = d.id "
                      "WHERE d.status IN ('Pending','Revision') ORDER BY d.id DESC", limit=20)
    codes = {c for r in rows + tickets + delegs for c in _codes(r.get("doer"))[:1]}
    names = tasks.names_for(sorted(codes))
    now = tasks.now()
    items = []
    for r in rows:
        since, due = tracker._dt(r.get("since")), tracker._dt(r.get("planned"))
        doer = (_codes(r.get("doer")) or [""])[0]
        d = _defn_for(r["db"], r.get("fms"))
        items.append({"kind": "FMS", "fms": (d or {}).get("title") or r.get("fms") or r["db"], "db": r["db"],
                      "task_id": r["task_id"], "task": (r.get("task") or "")[:120],
                      "details": (r.get("details") or "")[:120] or None, "project": r.get("project"),
                      "stuck_at": r.get("stage"), "with": names.get(doer, doer) or None,
                      "since": tracker._fmt(since), "waiting": tracker._dur(since), "deadline": tracker._fmt(due),
                      **({"overdue_by": tracker._dur(due)} if due and due < now else {}), "_s": since})
    for r in tickets:
        since, due = tracker._dt(r.get("since")), tracker._dt(r.get("planned"))
        items.append({"kind": "Support ticket", "task_id": f"ST-{r['id']}", "task": r["task_name"][:120],
                      "status": r["status"], "with": names.get(r.get("doer"), r.get("doer")),
                      "since": tracker._fmt(since), "waiting": tracker._dur(since), "deadline": tracker._fmt(due),
                      **({"overdue_by": tracker._dur(due)} if due and due < now else {}), "_s": since})
    for r in delegs:
        since, due = tracker._dt(r.get("since")), tracker._dt(r.get("planned"))
        items.append({"kind": "Delegation", "task_id": r["task_id"], "task": r["task_name"][:120],
                      "status": r["status"], "with": names.get(r.get("doer"), r.get("doer")),
                      "since": tracker._fmt(since), "waiting": tracker._dur(since), "deadline": tracker._fmt(due),
                      **({"overdue_by": tracker._dur(due)} if due and due < now else {}), "_s": since})
    items.sort(key=lambda x: x["_s"] or datetime.max)
    for x in items:
        x.pop("_s")
    out = {"searched_for": words, **({"project": proj} if proj else {}), "found": len(items),
           "open_work": items[:20],
           "note": "Open items only, longest-waiting first. 'with' is who must act now; 'since' is when it "
                   "reached that step."
                   + (" Tickets and delegations have no project field, so the project filter applies to FMS only."
                      if proj else "")}
    if not items:
        out["hint"] = "Nothing open matches all the words; try fewer or different words (or without the project)."
    if errors:
        out["sources_failed"] = errors[:3]
    return out


# ── 4. why is the task on this person ──────────────────────────────────────
RULE_WORDS = {
    "fixed": "a fixed doer named on the step (primary, with secondary / backup doers)",
    "raiser": "the person who raised the task",
    "raiser_hod": "the HOD of the person who raised the task",
    "step_doer": "whoever did an earlier step ({ref})",
    "field": "the person chosen in the form field '{ref}'",
    "pool": "a pool: the step's first named doer, the others in the pool may also act",
    "round_robin": "round robin: the step's named doers take turns",
    "map": "a mapping table (doer map '{ref}', read live from {table}, matched on {match})",
    "project": "project-wise doers: each project's own row on the step",
}


def _step_rows(defn, task_id, stage):
    ver = tasks._q("SELECT version FROM alcovedb_2024.fms_task_version WHERE task_db = "
                   f"{_lit(defn['task_db'])} AND task_id = {int(task_id)} ORDER BY id DESC", limit=1)
    v = int((ver[0].get("version") if ver else None) or defn.get("current_version") or 1)
    base = f"fms_id = {int(defn['fms_id'])} AND version = {v} AND COALESCE(is_view,1) = 1"
    st = tasks._q("SELECT step_code, title, doer_rule, doer_ref, primary_emp_code, secondary_emp_codes "
                  f"FROM alcovedb_2024.fms_step WHERE {base} AND step_code = {_lit(stage)}", limit=1)
    pds = tasks._q("SELECT project_name, primary_emp_code, secondary_emp_codes, doer_source, doer_ref "
                   f"FROM alcovedb_2024.fms_step_project_doer WHERE {base} AND step_code = {_lit(stage)}", limit=60)
    return (st[0] if st else None), pds, v


def _map_spec(defn, ref):
    rows = tasks._q("SELECT tracker_config FROM alcovedb_2024.fms_definition "
                    f"WHERE fms_id = {int(defn['fms_id'])}", limit=1)
    try:
        tc = json.loads((rows[0].get("tracker_config") if rows else None) or "{}") or {}
    except (TypeError, ValueError):
        tc = {}
    spec = (tc.get("doer_maps") or {}).get(ref) if isinstance(tc, dict) else None
    return spec if isinstance(spec, dict) else {}


def explain(scope, ref, hint="", db="", person=""):
    r = _one(ref, hint, db)
    if r["kind"] in ("Ticket", "Delegation", "MOM"):
        out, _ = r["_found"]
        rule = {"Ticket": "A support ticket's solver is the person the raiser chose when raising it (any active "
                          "employee). It shows to the raiser and the solver.",
                "Delegation": "A delegation's doer is the person it was given to by 'given_by' (their HOD, "
                              "reporting director or EA). It shows to the doer and the giver.",
                "MOM": "A MOM item's doer is the person named in the meeting minutes."}[r["kind"]]
        return {"task": out, "rule": rule}
    row = _full_row(r["db"], r["task_id"])
    if not row:
        raise tasks.ScopeError(f"Task #{r['task_id']} is gone.")
    defn = _defn_for(r["db"], row.get("fms"))
    stage = str(row.get("stage") or "").strip()
    doer = (_codes(row.get("doer")) or [""])[0]
    raiser = (_codes(row.get("raiser")) or [""])[0]
    pool = _codes(row.get("pool"))
    hod = _hod_of(doer)
    out = {"fms": (defn or {}).get("title") or row.get("fms") or r["db"], "db": r["db"], "task_id": row["task_id"],
           "task": row.get("task"), "project": row.get("project"), "step": stage or None,
           "status": "Cancelled" if str(row.get("live")) in ("0", "False") else row.get("status")}
    st, pds, ver, pd = None, [], None, None
    if defn and stage:
        st, pds, ver = _step_rows(defn, row["task_id"], stage)
        proj = str(row.get("project") or "").strip().upper()
        pd = next((p for p in pds if str(p.get("project_name") or "").strip().upper() == proj), None)
    p = actions.find_one(person) if (person or "").strip() else None
    codes = {doer, raiser, hod, *pool, (p or {}).get("code", "")}
    if st:
        codes |= set(_codes(st.get("primary_emp_code"))) | set(_codes(st.get("secondary_emp_codes")))
    if pd:
        codes |= set(_codes(pd.get("primary_emp_code"))) | set(_codes(pd.get("secondary_emp_codes")))
    names = tasks.names_for(sorted(c for c in codes if tasks._CODE_RE.match(c or "")))
    nm = lambda cs: ", ".join(names.get(c, c) for c in _codes(cs)) or "nobody"  # noqa: E731
    out["current_doer"] = names.get(doer, doer) or None
    if st:
        out["step_title"] = st.get("title")
        rule = (st.get("doer_rule") or "fixed").lower()
        rref = (st.get("doer_ref") or "").strip()
        spec = _map_spec(defn, rref) if rule in ("map", "project") and rref else {}
        how = {"rule": rule,
               "in_words": RULE_WORDS.get(rule, rule).format(
                   ref=rref or "-", table=spec.get("table") or "?",
                   match=", ".join(sorted((spec.get("match") or {}).keys())) or "?"),
               "source": f"fms_step {stage} of '{defn['fms_key']}' v{ver} (set in the FMS Designer)"}
        if pd:
            kind = str(pd.get("doer_source") or "person").lower()
            how["project_row"] = (f"Project '{pd['project_name']}' has its own row on this step "
                                  "(fms_step_project_doer): "
                                  + ("the task's raiser" if kind == "raiser" else
                                     f"read from doer map '{pd.get('doer_ref')}'" if kind != "person" else
                                     f"primary {nm(pd.get('primary_emp_code'))}, backup "
                                     f"{nm(pd.get('secondary_emp_codes'))}")
                                  + ". A project's own row replaces the step's doers (fms_engine.py:2330).")
        elif rule == "project":
            how["project_row"] = (f"No row for project '{row.get('project') or '-'}'"
                                  + (f"; the step reads doer map '{rref}'." if rref else "; nobody is named."))
        elif rule not in ("raiser", "raiser_hod", "step_doer", "field"):
            how["named_on_step"] = (f"primary {nm(st.get('primary_emp_code'))}, backup "
                                    f"{nm(st.get('secondary_emp_codes'))}")
        out["doer_rule"] = how
        expected = set(_codes(st.get("primary_emp_code")) + _codes(st.get("secondary_emp_codes")))
        if pd:
            expected = set(_codes(pd.get("primary_emp_code")) + _codes(pd.get("secondary_emp_codes")))
        if doer and rule in ("fixed", "pool", "round_robin") and expected and doer not in expected \
                and not (pd and str(pd.get("doer_source") or "").lower() == "raiser"):
            out["note"] = ("The current doer is not among the step's named doers: the task was probably "
                           "reassigned (transfer / PC desk) after it reached this step, or the step's doers "
                           "were changed later.")
        out["can_act_now"] = ("the doer and the pool (fms_submitters, fms_engine.py:6147), plus this FMS's super "
                              "users and the All Access Admins")
    elif defn:
        out["doer_rule"] = {"rule": "unknown", "in_words": f"Step {stage or '-'} is not in this FMS's definition "
                                                           "(an old or finished task); its doer was set when it "
                                                           "reached that step."}
    else:
        out["doer_rule"] = {"rule": "legacy", "in_words": "This FMS is not on the FMS Engine: its doer is set by "
                                                          "the portal's own code for that FMS (APP.py), usually "
                                                          "the person chosen on the form, the HOD, or the stage's "
                                                          "fixed person."}
    out["shown_to"] = {"doer": names.get(doer, doer) or None,
                       "pool": [names.get(c, c) for c in pool if c != doer] or None,
                       "raiser": names.get(raiser, raiser) or None,
                       "hod_of_doer": names.get(hod, hod) or None,
                       "rule": "An FMS task shows on the dashboards of its doer, the pool, the raiser and the "
                               "doer's HOD (fms_engine.py:5964), and to the FMS's viewers / super users and "
                               "admins (fms_engine.py:2974)."}
    if p:
        pc, why = p["code"], []
        if pc == doer:
            why.append("they are the current doer (see doer_rule)")
        if pc in pool and pc != doer:
            why.append("they are in the step's pool (backup doer), so they may act on it too")
        if pc == raiser:
            why.append("they raised the task")
        if pc == hod and doer:
            why.append(f"they are the HOD of the doer {names.get(doer, doer)}")
        if not why:
            acc = tasks._q("SELECT role FROM alcovedb_2024.fms_access WHERE is_view = 1 AND "
                           f"UPPER(TRIM(emp_code)) = '{pc}'", limit=5)
            if defn:
                acc += tasks._q("SELECT role FROM alcovedb_2024.fms_definition_access WHERE is_view = 1 AND "
                                f"fms_id = {int(defn['fms_id'])} AND UPPER(TRIM(emp_code)) = '{pc}'", limit=5)
            roles = sorted({a["role"] for a in acc if a.get("role") in ("admin", "designer", "viewer", "superuser")})
            if roles:
                why.append("they are on this FMS's view-all list as " + "/".join(roles))
            elif pc in FMS_VIEW_CANCEL_ONLY:
                why.append("they are an All Access Admin (they see every FMS task)")
        out["person"] = {"name": p["name"], "why_they_see_it": why or [
            "None of the portal's rules puts this task on them: they are not its doer, pool, raiser, the doer's "
            "HOD or on a view list. If their dashboard shows it, ask the PC to check the task's pool."]}
    return out


# ── 5. cancel, or ask for it ───────────────────────────────────────────────
def _is_engine_admin(codes):
    rows = tasks._q("SELECT 1 AS ok FROM alcovedb_2024.fms_access WHERE is_view = 1 AND role = 'admin' "
                    f"AND UPPER(TRIM(emp_code)) IN ({tasks._in_list(sorted(codes))})", limit=1)
    return bool(rows)


def _cancel_desk(defn):
    """Who a cancellation request goes to: this FMS's super users, else the
    Process Coordinators who cancel on the portal (active ones)."""
    cands = []
    if defn:
        cands += [r["emp_code"].strip().upper() for r in tasks._q(
            "SELECT emp_code FROM alcovedb_2024.fms_definition_access WHERE is_view = 1 AND role = 'superuser' "
            f"AND fms_id = {int(defn['fms_id'])}", limit=5) if tasks._CODE_RE.match(str(r.get("emp_code") or "").strip().upper())]
    cands += list(PC_CANCEL_DESK)
    for c in cands:
        e = actions.employee(c)
        if e:
            return e
    return None


def _tomorrow_due():
    d = tasks.now().date() + timedelta(days=1)
    if d.weekday() == 6:
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d") + " 18:00"


def prepare_cancel(scope, phone, ref, reason, hint="", db="", attach=False):
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise tasks.ScopeError("Give the reason for cancelling.")
    me = scope.me["emp_code"]
    mine = set(_mine(scope))
    r = _one(ref, hint, db)
    if r["kind"] in ("Ticket", "Delegation", "MOM"):
        if scope.all_access:
            kind = {"Ticket": "ticket", "Delegation": "delegation", "MOM": "mom"}[r["kind"]]
            return actions.prepare_cancel(scope, phone, kind, r["task_id"], reason)
        return _ask_ticket(scope, phone, f"{r['kind']} {r['task_id']}", r.get("task"), reason, None)
    row = _full_row(r["db"], r["task_id"])
    if not row:
        raise tasks.ScopeError(f"Task #{r['task_id']} is gone.")
    title = _title_of({**r, **row, "kind": "FMS"})
    if str(row.get("live")) in ("0", "False") or str(row.get("status") or "").strip().lower() in TERMINAL:
        card = _fms_card(scope, r["db"], r["task_id"]) or {}
        raise tasks.ScopeError(f"{title} #{r['task_id']} is already {card.get('status') or row.get('status')}"
                               + (f" (by {card['cancelled']['by']} on {card['cancelled']['at']})"
                                  if card.get("cancelled") else "") + ": nothing to cancel.")
    defn = _defn_for(r["db"], row.get("fms"))
    what = f"*{title}* #{r['task_id']}: {row.get('task') or ''} (at {row.get('stage') or '-'}, {row.get('project') or '-'})"
    # (a) the portal lets the asker cancel it outright
    # fms_engine.py:2982 fms_can_cancel (engine admins); APP.py:33435 /fms/cancel_task lets the
    # FMS_VIEW_CANCEL_ONLY IDs cancel on every discovered FMS, engine schemas included
    engine_ok = bool(defn) and (bool(mine & FMS_VIEW_CANCEL_ONLY) or _is_engine_admin(mine))
    legacy_ok = not defn and bool(mine & FMS_VIEW_CANCEL_ONLY)
    if engine_ok or legacy_ok:
        if not attach or not actions._media(phone):
            raise tasks.ScopeError("The portal needs a proof file to cancel a task: send it on WhatsApp first, "
                                   "then ask again (attach_last_file).")
        params = {"db": r["db"], "task_id": int(r["task_id"]), "reason": reason[:1000],
                  "fms_key": (defn or {}).get("fms_key"), "stage": str(row.get("stage") or "").strip(),
                  "path": "engine" if engine_ok else "legacy"}
        summary = (f"CANCEL {what}\n• Reason: {reason}\n• Proof: {actions._media(phone).get('name') or 'your file'}"
                   "\n• The task is hidden from every dashboard and logged as cancelled by you.")
        return features.propose(phone, NAME, "cancel", params, summary, me)
    # (b) the asker is the step's doer and the step has a decision that cancels it
    if defn:
        decs = tasks._q("SELECT label FROM alcovedb_2024.fms_step_decision WHERE "
                        f"fms_id = {int(defn['fms_id'])} AND version = {int(defn.get('current_version') or 1)} "
                        f"AND COALESCE(is_view,1) = 1 AND step_code = {_lit(row.get('stage') or '')} "
                        "AND LOWER(counts_as) = 'cancel'", limit=3)
        holders = {*_codes(row.get("doer")), *_codes(row.get("pool"))}
        if decs and mine & holders:
            return actions.prepare_fms_submit(scope, phone, r["db"], int(r["task_id"]), decs[0]["label"], reason,
                                              attach_last_file=bool(attach and actions._media(phone)))
    # (c) ask the people who can
    return _ask_ticket(scope, phone, f"{title} #{r['task_id']}", row.get("task"), reason, defn,
                       db=r["db"], project=row.get("project"))


def _ask_ticket(scope, phone, label, task_name, reason, defn, db="", project=""):
    desk = _cancel_desk(defn)
    if not desk:
        raise tasks.ScopeError("You can't cancel this task yourself, and no FMS admin is reachable; ask the PC.")
    text = (f"Please cancel {label}" + (f" ({task_name})" if task_name else "")
            + (f", project {project}" if project else "") + (f" [db {db}]" if db else "") + f". Reason: {reason}")
    res = actions.prepare_ticket(scope, phone, desk["code"], text[:480], _tomorrow_due())
    res["why_a_ticket"] = ("On the portal only the FMS admins (All Access Admins / FMS Engine admins) cancel tasks; "
                           "you are not one, so this raises a support ticket asking them to.")
    return res


def _lock_open(cur, db, tid, stage):
    """The task row, locked, if still open at `stage` (else WriteError)."""
    import writes
    cols = _columns().get(db)
    if not cols or "is_view" not in cols:
        raise writes.WriteError(f"'{db}' cannot be cancelled from here.")
    st = "`current_stage`" if "current_stage" in cols else "NULL"
    cur.execute(f"SELECT task_id, status, {st} AS stage FROM `{db}`.`tasks` "
                "WHERE task_id = %s AND is_view = 1 FOR UPDATE", (tid,))
    row = cur.fetchone()
    if not row:
        raise writes.WriteError(f"#{tid} was not found or is already cancelled.")
    if str(row.get("stage") or "").strip() != (stage or ""):
        raise writes.WriteError(f"#{tid} moved on to {row.get('stage')} meanwhile; ask again.")
    return row


def _exec_cancel(p, actor, phone):
    import writes
    db, tid = _safe_db(p["db"]), int(p["task_id"])
    if p["path"] == "engine":
        with writes.tx() as cur:          # permission and state re-checked at YES time
            cur.execute("SELECT emp_code FROM alcovedb_2024.fms_access WHERE is_view = 1 AND role = 'admin' "
                        "AND UPPER(TRIM(emp_code)) = %s", (actor,))
            if not cur.fetchone() and actor not in FMS_VIEW_CANCEL_ONLY:
                raise writes.WriteError("you are not an FMS admin (only they cancel FMS tasks).")
            _lock_open(cur, db, tid, p.get("stage"))
        att = actions._upload_media(phone, p["fms_key"])
        with writes.engine_ctx(actor) as e:
            try:      # fms_engine.py:5403: locks the row again, logs task_updates + fms_task_cancellations
                ok = e.fms_cancel(p["fms_key"], tid, p["reason"], att, actor)
            except e.FmsError as exc:
                raise writes.WriteError(str(exc))
        if not ok:
            raise writes.WriteError(f"#{tid} was not open any more.")
        return f"Cancelled #{tid} ({p['fms_key']}). It is off every dashboard and logged as cancelled by you."
    if actor not in FMS_VIEW_CANCEL_ONLY:
        raise writes.WriteError("only the All Access Admins cancel tasks on this FMS.")
    att = actions._upload_media(phone, "cancel_" + db)
    with writes.tx() as cur:               # APP.py:33480 _fms_cancel_one, on the locked row
        row = _lock_open(cur, db, tid, p.get("stage"))
        cur.execute(f"UPDATE `{db}`.`tasks` SET is_view = 0, status = 'Cancelled' WHERE task_id = %s AND is_view = 1",
                    (tid,))
        cur.execute("INSERT INTO alcovedb_2024.fms_task_cancellations (source_db, task_id, prev_status, prev_stage, "
                    "attachment_path, remark, cancelled_by, cancelled_by_emp_code, cancelled_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())",
                    (db, str(tid), row.get("status"), row.get("stage"), att, p["reason"], actor, actor))
    return f"Cancelled #{tid} ({db}). It is off every dashboard and logged as cancelled by you."


# ── entry point ─────────────────────────────────────────────────────────────
def run(scope, phone, name, args, state):
    ref = str(args.get("id") or "").strip()
    if len(ref) > 60:
        raise tasks.ScopeError("Give just the task number.")
    if name == "finder_by_id":
        return by_id(scope, ref, args.get("hint") or "", args.get("db") or "")
    if name == "finder_search":
        return search(scope, args.get("text") or "", args.get("project") or "")
    if name == "finder_explain_doer":
        return explain(scope, ref, args.get("hint") or "", args.get("db") or "", args.get("person") or "")
    if name == "finder_prepare_cancel":
        return prepare_cancel(scope, phone, ref, args.get("reason") or "", args.get("hint") or "",
                              args.get("db") or "", bool(args.get("attach_last_file")))
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {"cancel": _exec_cancel}
JOBS = []
