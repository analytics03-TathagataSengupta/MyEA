"""
FMS flowchart, generated (owner, Dec-2026 requests: "Give me flowchart of
budget actual sangam", "boq ka flowchart do", "FMS WO all project, new task
creation, new labour ... ye sab flowchart do").

The core tool send_signed_flowchart sends the SIGNED (approved) PDF the PC
uploaded, when one exists. flowchart_fms is the fallback / complement: it
draws the flow from the CURRENT system setup, one section per FMS in one PDF:

  * FMS Engine FMS: read live from alcovedb_2024.fms_definition / fms_step /
    fms_edge / fms_step_decision / fms_step_project_doer /
    fms_definition_access (the same tables the portal's own chart reads,
    New Intrasite V2/fms_flowchart.py:1-28 chart_model). The doer wording
    follows fms_flowchart.py:174 _who / :214 _note_line, the branch rules
    fms_flowchart.py:330-375 (decision -> its to_step, conditional edges,
    Cancel), the raiser wording fms_flowchart.py:251 raiser_names, the doer
    rules fms_engine.py:2298 fms_assignees, the deadline rules
    fms_engine.py:517 fms_step_deadline (1 day = 8.5 working hours,
    fms_engine.py:117).
  * FMS still hard-coded in the portal (not on the engine): LEGACY below,
    each step cited to its file:line.

Names are matched in any spelling / abbreviation: the portal's own
FMS-name rules (process_change_links.py _RULES, vendored), the menu names
(fms_menu_names.py) and word overlap with the titles. Read-only; the PDF
shows the process only (names and designations of doers, nothing personal).
"""

import io
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

import tasks

NAME = "flowchart"
PROMPT = ("- FMS flowcharts: when someone wants the flowchart of an FMS, first try send_signed_flowchart "
          "(fms_catalog shows signed_flowchart); if there is no signed copy (or they want the current one), "
          "call flowchart_fms with every FMS they named (one list item per FMS, as they wrote it, in English "
          "letters) - it makes ONE PDF with a section per FMS. Say the generated chart is \"from the current "
          "system setup, not the signed copy\". If it returns need_choice, ask which one they meant (show "
          "the candidates) before calling it again.")

_LIST = {"type": "array", "minItems": 1, "maxItems": 8,
         "items": {"type": "string"},
         "description": "One item per FMS: its name as the asker wrote it (any abbreviation, e.g. "
                        "'budget actual sangam', 'boq', 'WO all project', 'new labour'), or the fms_key."}
TOOLS = [
    {"name": "flowchart_fms", "who": "all",
     "description": "Draw the flowchart of one or more FMS from the CURRENT system setup (not the signed "
                    "copy) as one A4 PDF, sent with the reply: every step in order with its code, what is "
                    "done, who does it (by name / role / project), time allowed, and the Yes / No / Cancel "
                    "branches; a step table and project-wise doers follow. Works for FMS Engine FMS and the "
                    "hard-coded ones (Sales Collection, Scaffolding). Prefer send_signed_flowchart when a "
                    "signed copy exists and they want the approved one.",
     "input_schema": {"type": "object", "properties": {"fms": _LIST}, "required": ["fms"],
                      "additionalProperties": False}},
]

_VENDOR = str(Path(__file__).resolve().parent.parent / "vendor" / "intrasite")
_CODE_RE = re.compile(r"^[A-Z]{2}\d{6}$")


def _vendor(mod):
    """A vendored portal module (pure parts only), or None if missing."""
    if _VENDOR not in sys.path:
        sys.path.insert(0, _VENDOR)
    try:
        return __import__(mod)
    except Exception:  # noqa: BLE001 - matching still works on titles alone
        return None


# ══════════════════════════════════════════════════════════════════════════
#  HARD-CODED (LEGACY) FMS  -  not on the FMS Engine
# ══════════════════════════════════════════════════════════════════════════
# Step dicts: code, type (start / process / decision / stop), title, who,
# tat, branches [(label, kind, to)], codes (emp codes named, resolved to
# names), cite.
_SC = "New Intrasite V2/APP.py"
LEGACY = {
    "sales_collection": {
        "title": "FMS - SALES COLLECTION",
        "aliases": "sales collection payment follow up demand curve duets sangam",
        "replaces": "sales_collection_fms",       # its engine definition is only a draft
        "source": f"{_SC}:45493-45649 (_SC_CFG, _SC_SLA_H, _sc_build_steps)",
        "raised_by": "Automatic: the demand schedule (Sangam from the ERP API item 37) or the project's "
                     "Sales person adding it (can_add)",
        "project_doers": [   # APP.py:45504-45540 _SC_CFG
            ("THE CURVE", "AR002208", "AR000623"),
            ("ALCOVE DUETS", "AR002213", "AR000623"),
            ("NEW KOLKATA - SANGAM", "AR000623", ""),
        ],
        "steps": [
            {"code": "P1", "type": "process", "title": "GENERATE DEMAND IN ERP",
             "who": "project", "tat": "As scheduled (ERP)", "branches": [("Yes", "yes", "P2")],
             "cite": f"{_SC}:45614"},
            {"code": "P2", "type": "process", "title": "INTIMATE DEMAND GENERATED TO CLIENT (PHONE CALL)",
             "who": "project", "tat": "2 days (17 working hours)", "branches": [("Yes", "yes", "P3")],
             "cite": f"{_SC}:45622"},
            {"code": "P3", "type": "decision", "title": "HAS PAYMENT BEEN RECEIVED? (ERP)",
             "who": "project", "tat": "3 days (25.5 working hours)",
             "branches": [("Yes", "yes", "STOP"), ("No", "no", "P4")], "cite": f"{_SC}:45630"},
            {"code": "P4", "type": "process", "title": "PAYMENT FOLLOW UP (PHONE CALL)",
             "who": "project", "tat": "2 days (17 working hours)",
             "branches": [("Yes - check payment again", "back", "P3")], "cite": f"{_SC}:45638"},
            {"code": "STOP", "type": "stop", "title": "DONE (PAYMENT RECEIVED)", "branches": []},
        ],
    },
    "scaffolding": {
        "title": "SCAFFOLDING REQUISITION / ISSUE / RETURN",
        "aliases": "scaffolding scaffold shuttering requisition issue receive merge stock good stock",
        "source": "New Intrasite V2/scaffolding_stages.py:1-64",
        "raised_by": "Anyone signed in who is not view-only (scaffolding_stages.py:495 /scaffolding/create)",
        "steps": [
            {"code": "APPROVAL", "type": "decision", "title": "APPROVE THE SCAFFOLDING REQUISITION?",
             "who": "codes", "codes": ["AR001635", "AR000345"], "tat": "1 working day (8.5 h) from raising",
             "branches": [("Yes", "yes", "ISSUE"), ("No", "no", "REJECTED")],
             "cite": "scaffolding_stages.py:6-7, 47-51, 556"},
            {"code": "ISSUE", "type": "process", "title": "ISSUE THE MATERIAL (PART ISSUES ALLOWED, OR "
                                                         "'ISSUE COMPLETE')",
             "who": "codes", "codes": ["AR001635", "AR000345"], "tat": "1 working day from the approval",
             "branches": [("Issued", "yes", "RECEIVE")], "cite": "scaffolding_stages.py:8-9, 591"},
            {"code": "RECEIVE", "type": "process", "title": "RECEIVE THE MATERIAL BACK INTO MERGE STOCK",
             "who": "codes", "codes": ["AR001635", "AR000345"],
             "tat": "1 working day from the later of the issue and the date of return",
             "branches": [("Received", "yes", "MERGE")], "cite": "scaffolding_stages.py:10-11, 436"},
            {"code": "MERGE", "type": "process", "title": "SORT MERGE STOCK INTO REPAIR / PAINTING / SCRAP; "
                                                         "THE REST OK",
             "who": "codes", "codes": ["AR000345"], "tat": "No deadline set",
             "branches": [("Sorted", "yes", "GOOD")], "cite": "scaffolding_stages.py:12-14, 58"},
            {"code": "GOOD", "type": "decision", "title": "APPROVE THE OK QTY INTO GOOD STOCK?",
             "who": "codes", "codes": ["AR001635"], "tat": "No deadline set",
             "branches": [("Yes (all back and approved)", "yes", "DONE"),
                          ("No - back to Merge Stock for re-sorting", "no", "MERGE")],
             "cite": "scaffolding_stages.py:15-17, 59, 749"},
            {"code": "DONE", "type": "stop", "title": "COMPLETED", "branches": []},
            {"code": "REJECTED", "type": "stop", "title": "REJECTED", "branches": []},
        ],
    },
}


# ══════════════════════════════════════════════════════════════════════════
#  MATCHING A NAME TO AN FMS
# ══════════════════════════════════════════════════════════════════════════
_STOP = set("""fms flowchart flowcharts flow chart charts diagram the of for a an and give me send share i want
need please pls plz kindly mujhe muje mujhko hame humein ka ki ke ko do de dijiye dena dedo chahiye chaiye ye yeh
sab sabka sabhi aur bhi amake amar dao din er ta ar o ebong ki to is it this that all_fms vs versus process
""".split())
_SYN = {"labor": "labour", "labours": "labour", "materials": "material", "workorder": "wo", "pettycash": "petty",
        "estimate": "estimation", "registartion": "registration", "milap": "milaap", "ba": "budget actual",
        "lmmm": "labour material modification merge", "lmm": "labour material modification merge",
        "boqs": "boq", "modifications": "modification", "creations": "creation", "duet": "duets",
        "triveni-cam": "triveni cam", "ntc": "new task creation", "nlc": "new labour creation",
        "nmc": "new material creation"}


def _words(text):
    text = re.sub(r"[_​]+", " ", str(text or "").lower())
    text = text.replace("work order", "wo").replace("budget vs actual", "budget actual")
    out = []
    for w in re.findall(r"[a-z0-9]+", text):
        for x in _SYN.get(w, w).split():
            if len(x) > 4 and x.endswith("s") and not x.endswith("ss"):
                x = x[:-1]
            if x not in _STOP:
                out.append(x)
    return out


_CATALOG = {"at": 0.0, "rows": None}


def catalog():
    """[{key, title, status, kind, words, part}] of every FMS one can chart:
    engine definitions (is_view = 1, published or draft), their menu parts
    (fms_menu_names.FMS_VIEWS), and LEGACY. Cached 10 minutes."""
    if _CATALOG["rows"] is not None and time.time() - _CATALOG["at"] < 600:
        return _CATALOG["rows"]
    menu = _vendor("fms_menu_names")
    rows = tasks._q("SELECT fms_id, fms_key, title, menu_group, status FROM alcovedb_2024.fms_definition "
                    "WHERE is_view = 1 ORDER BY title", limit=400)
    replaced = {v.get("replaces") for v in LEGACY.values()}
    out = []
    for r in rows:
        key = r["fms_key"]
        if key in replaced:
            continue
        label = menu.menu_label(key, r["title"]) if menu else r["title"]
        out.append({"key": key, "title": label, "status": r.get("status") or "", "kind": "engine",
                    "words": set(_words(f"{label} {r['title']} {key}")), "part": None})
        for view, plabel, steps in ((menu.FMS_VIEWS.get(key) if menu else None) or ()):
            out.append({"key": f"{key}:{view}", "title": plabel, "status": r.get("status") or "",
                        "kind": "engine", "words": set(_words(plabel)), "part": (key, view, tuple(steps))})
    for key, d in LEGACY.items():
        out.append({"key": key, "title": d["title"], "status": "live (hard-coded)", "kind": "legacy",
                    "words": set(_words(f"{d['title']} {d.get('aliases', '')}")), "part": None})
    _CATALOG.update(at=time.time(), rows=out)
    return out


def _hit(q, words):
    return q in words or any(len(q) >= 4 and (w.startswith(q) or q.startswith(w)) and len(w) >= 4 for w in words)


def resolve(text, cat=None):
    """("ok", entry) | ("choose", [entries]) | ("none", [entries])."""
    cat = catalog() if cat is None else cat
    raw = str(text or "").strip()
    by_key = {e["key"].lower(): e for e in cat}
    if raw.lower() in by_key:
        return "ok", by_key[raw.lower()]
    q = list(dict.fromkeys(_words(raw)))
    if not q:
        return "none", []
    scored = []
    for e in cat:
        n = sum(1 for w in q if _hit(w, e["words"]))
        if n:
            scored.append((n / len(q), e))
    full = [e for s, e in scored if s == 1]
    pcl = _vendor("process_change_links")
    try:
        ruled = pcl.guess_fms_keys(raw) if pcl else []
    except Exception:  # noqa: BLE001
        ruled = []
    if len(full) == 1:
        return "ok", full[0]
    if len(full) > 1:
        # the base FMS whose title words are in every other match's title
        # ("boq" -> PREPARATION OF BOQ, not ... FOR IT / ... TRIVENI CAM)
        base = [e for e in full if all(e["words"] <= o["words"] for o in full if o is not e)]
        if len(base) == 1:
            return "ok", base[0]
        rk = [e for e in full if e["key"] in ruled[:1]]
        if len(rk) == 1 and len(ruled) == 1:
            return "ok", rk[0]
        return "choose", full[:10]
    if len(ruled) == 1 and ruled[0] in by_key:
        return "ok", by_key[ruled[0]]
    best = sorted(scored, key=lambda x: -x[0])
    top = [e for s, e in best if s >= 0.5][:8]
    return ("choose", top) if top else ("none", [])


# ══════════════════════════════════════════════════════════════════════════
#  READING ENGINE DEFINITIONS (all requested FMS in a few queries)
# ══════════════════════════════════════════════════════════════════════════
def _lit(s):
    return "'" + re.sub(r"[^A-Za-z0-9_]", "", str(s)) + "'"


def _codes(*vals):
    out = []
    for v in vals:
        for c in re.split(r"[,;\s]+", str(v or "")):
            c = c.strip().upper()
            if c and c not in out:
                out.append(c)
    return out


def _json(v):
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v) if v else {}
    except (TypeError, ValueError):
        return {}


def _int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def read_engine(keys):
    """{fms_key: raw definition dict} for the engine FMS keys given."""
    if not keys:
        return {}
    lst = ",".join(_lit(k) for k in keys)
    defs = tasks._q("SELECT fms_id, fms_key, title, status, current_version, raise_open, raise_modes, "
                    f"tracker_config FROM alcovedb_2024.fms_definition WHERE fms_key IN ({lst}) AND is_view = 1",
                    limit=20)
    if not defs:
        return {}
    pairs = [(_int(d["fms_id"]), _int(d.get("current_version"), 1)) for d in defs]
    where = " OR ".join(f"(fms_id = {f} AND version = {v})" for f, v in pairs)
    base = f"({where}) AND COALESCE(is_view, 1) = 1"
    steps = tasks._q(f"SELECT * FROM alcovedb_2024.fms_step WHERE {base} ORDER BY fms_id, sort, step_code",
                     limit=600)
    edges = tasks._q("SELECT fms_id, from_step, to_step, branch, condition_json, priority FROM "
                     f"alcovedb_2024.fms_edge WHERE {base} ORDER BY fms_id, from_step, priority", limit=1500)
    decs = tasks._q("SELECT fms_id, step_code, label, to_step, counts_as, needs_remark, sort FROM "
                    f"alcovedb_2024.fms_step_decision WHERE {base} ORDER BY fms_id, step_code, sort", limit=1500)
    pds = tasks._q("SELECT fms_id, step_code, project_name, doer_source, doer_ref, primary_emp_code, "
                   f"secondary_emp_codes FROM alcovedb_2024.fms_step_project_doer WHERE {base} "
                   "ORDER BY fms_id, step_code, project_name", limit=1500)
    ids = ",".join(str(f) for f, _ in pairs)
    raisers = tasks._q("SELECT fms_id, emp_code FROM alcovedb_2024.fms_definition_access WHERE is_view = 1 "
                       f"AND role = 'raiser' AND fms_id IN ({ids})", limit=500)
    out = {}
    for d in defs:
        fid = _int(d["fms_id"])
        mine = lambda rows: [r for r in rows if _int(r.get("fms_id")) == fid]  # noqa: E731
        out[d["fms_key"]] = {**d, "tracker_config": _json(d.get("tracker_config")),
                             "steps": mine(steps), "edges": mine(edges), "decisions": mine(decs),
                             "project_doers": mine(pds), "raisers": [r["emp_code"] for r in mine(raisers)]}
    return out


def people(codes):
    """{CODE: "Name (Designation)"} from the employee master (no personal fields)."""
    codes = sorted({c for c in codes if _CODE_RE.match(c or "")})
    if not codes:
        return {}
    rows = tasks._q("SELECT Emp_Code, Person_Accountable AS n, Designation AS d FROM alcovedb_2024.Employee_Master "
                    f"WHERE Emp_Code IN ({tasks._in_list(codes)})", limit=len(codes) + 5)
    out = {}
    for r in rows:
        n, d = (r.get("n") or "").strip(), (r.get("d") or "").strip()
        out[str(r["Emp_Code"]).strip().upper()] = f"{n} ({d})" if n and d else (n or d)
    return out


# ══════════════════════════════════════════════════════════════════════════
#  MODEL: one FMS -> {title, subtitle, raised_by, steps:[...], annex:[...]}
# ══════════════════════════════════════════════════════════════════════════
def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v or "")
    return str(int(f)) if f.is_integer() else f"{f:g}"


def tat_text(st):
    """Time allowed in words (fms_engine.py:517 fms_step_deadline)."""
    tv, unit = st.get("tat_value"), str(st.get("tat_unit") or "hours").lower()
    rule = str(st.get("deadline_rule") or "after_previous").lower()
    n = _num(tv) if tv not in (None, "") else ""
    word = "day" if unit.startswith("d") else ("minute" if unit.startswith("m") else "hour")
    amount = f"{n} {word}{'' if n == '1' else 's'}" if n and n != "0" else ""
    fixed = str(st.get("fixed_time") or "").strip()[:5]
    anchor = str(st.get("deadline_anchor_step") or "").strip()
    if rule == "after_raise":
        return f"{amount} from when the task was raised" if amount else ""
    if rule == "after_step":
        return f"{amount} after step {anchor} is done" if amount else ""
    if rule == "fixed_time":
        return (f"{amount}, due at {fixed}" if amount else f"by {fixed}") if fixed else amount
    if rule == "calendar_days":
        return f"{n} calendar days" + (f", by {fixed}" if fixed else "") if n else ""
    if rule == "month_day":
        return f"by day {n} of the month" + (f", {fixed}" if fixed else "") if n else ""
    if rule == "field_date":
        return f"{n} days from the date in '{anchor.lstrip('@')}'" if n else f"by the date in '{anchor.lstrip('@')}'"
    return f"{amount} from reaching this step" if amount else ""


def _kind(label, counts=None):
    low, c = str(label or "").strip().lower(), str(counts or "").strip().lower()
    if c == "cancel" or low == "cancel":
        return "cancel"
    if c == "no" or low == "no":
        return "no"
    if c == "yes" or low == "yes":
        return "yes"
    return "plain"


def condition_text(cond):
    """condition_json in words (fms_flowchart.py:107 condition_text)."""
    cond = _json(cond)
    if not isinstance(cond, dict) or not cond:
        return ""
    parts = _cond_parts(cond)
    return ("If " + " and ".join(parts)) if parts else ""


def _cond_parts(cond):
    out, lst = [], (lambda v: list(v) if isinstance(v, (list, tuple)) else [v])
    if cond.get("raiser_in"):
        out.append("raised by " + " or ".join(map(str, lst(cond["raiser_in"]))))
    if cond.get("raiser_not_in"):
        out.append("not raised by " + " or ".join(map(str, lst(cond["raiser_not_in"]))))
    if cond.get("returned_from"):
        out.append("sent back from " + " or ".join(map(str, lst(cond["returned_from"]))))
    if cond.get("project_in"):
        out.append("project is " + " or ".join(map(str, lst(cond["project_in"]))))
    for fc in lst(cond.get("field") or []):
        if isinstance(fc, dict) and fc.get("key"):
            lab = str(fc["key"]).replace("_", " ")
            if "in" in fc:
                out.append(f"{lab} is " + " or ".join(map(str, lst(fc["in"]))))
            elif "not_in" in fc:
                out.append(f"{lab} is not " + " or ".join(map(str, lst(fc["not_in"]))))
            elif "eq" in fc or "equals" in fc:
                out.append(f"{lab} is {fc.get('eq', fc.get('equals'))}")
            else:
                out.append(f"{lab} is filled")
    subs = [" and ".join(_cond_parts(c)) for c in lst(cond.get("any") or []) if isinstance(c, dict)]
    subs = [s for s in subs if s]
    if subs:
        out.append("(" + " OR ".join(subs) + ")" if len(subs) > 1 else subs[0])
    return out


def _branches(code, decs, edges, stop):
    """[(label, kind, to, cond, remark)] of one step (fms_flowchart.py:330-375)."""
    out = []

    def add(label, kind, to, cond="", remark=False):
        for i, b in enumerate(out):
            if b[2] == to and b[1] == kind and b[3] == cond:
                if label and label.lower() not in b[0].lower():
                    out[i] = ((b[0] + " / " if b[0] else "") + label, kind, to, cond, b[4] or remark)
                return
        out.append((label, kind, to, cond, remark))

    mine = [e for e in edges if e.get("from_step") == code]
    used = set()
    for d in decs:
        lab = str(d.get("label") or "").strip()
        kind = _kind(lab, d.get("counts_as"))
        remark = bool(_int(d.get("needs_remark")))
        same = [i for i, e in enumerate(mine) if str(e.get("branch") or "").strip().lower() == lab.lower()]
        if kind == "cancel":
            used.update(same)
            add(lab or "Cancel", "cancel", None, "", remark)
            continue
        conds = [i for i in same if _json(mine[i].get("condition_json"))]
        for i in conds:
            used.add(i)
            add(lab, kind, mine[i].get("to_step"), condition_text(mine[i].get("condition_json")), remark)
        to = d.get("to_step") or None
        for i in same:
            if i not in conds and (to is None or mine[i].get("to_step") == to):
                used.add(i)
                to = to or mine[i].get("to_step")
        add(lab, kind, to or (stop if kind != "no" else None), "Otherwise" if conds else "", remark)
    for i, e in enumerate(mine):
        if i in used:
            continue
        br = str(e.get("branch") or "").strip()
        add(br, _kind(br), e.get("to_step"), condition_text(e.get("condition_json")))
    return out


def _raised_by(d, names):
    """fms_flowchart.py:251 raiser_names."""
    if _int(d.get("raise_open")):
        return "Any employee"
    tc = d.get("tracker_config") or {}
    codes, maps = set(_codes(*d.get("raisers") or [])), []
    for rule in tc.get("raise_when") or []:
        if isinstance(rule, dict):
            codes |= set(_codes(*(rule.get("raiser_in") or [])))
            if rule.get("raiser_map"):
                maps.append(str(rule["raiser_map"]))
    auto = "SYSTEM" in codes
    codes.discard("SYSTEM")
    out = [f"{m} as per the {m} map" for m in maps]
    out += ["Departmental HODs"] if "HOD" in codes else []
    out += [names.get(c, c) for c in sorted(codes - {"HOD"})]
    if out:
        return ", ".join(out)
    modes = {m.strip().lower() for m in str(d.get("raise_modes") or "").split(",")}
    for m, txt in (("public", "Public form"), ("link", "Handed over from another FMS"),
                   ("api", "Automatic (ERP / API feed)"), ("schedule", "Automatic (scheduled)")):
        if m in modes:
            return txt
    return "Automatic (system)" if auto else "The FMS's raisers"


def _who(st, pds, names, maps, titles):
    """(short text for the box, [annexure lines]) - fms_flowchart.py:174 _who, fms_engine.py:2298."""
    rule = str(st.get("doer_rule") or "fixed").lower()
    ref = str(st.get("doer_ref") or "").strip()
    prim, sec = _codes(st.get("primary_emp_code")), _codes(st.get("secondary_emp_codes"))
    sec = [c for c in sec if c not in prim]
    nm = lambda cs: ", ".join(names.get(c, c) for c in cs)  # noqa: E731
    map_label = lambda r: ((maps.get(r) or {}).get("label") or r or "mapping")  # noqa: E731
    if rule == "raiser":
        who = "The raiser of the task"
    elif rule == "raiser_hod":
        who = "HOD of the raiser"
    elif rule == "step_doer":
        who = f"Same person who did {ref} ({titles.get(ref, '')})".replace(" ()", "") if ref else \
            "Doer of an earlier step"
    elif rule == "field" and ref.lower() in ("hod_id", "hod"):
        who = "HOD of the task"
    elif rule == "field":
        who = f"The person chosen in the form field '{ref.replace('_', ' ')}'"
    elif rule == "map":
        who = f"As per the {map_label(ref)} map"
    elif rule == "project":
        who = (f"As per the {map_label(ref)} map / project-wise" if ref else "Project-wise")
    elif rule == "round_robin":
        who = "Round robin: " + nm(prim + sec)
    else:
        who = nm(prim[:1] or sec[:1])
    lines = []
    if rule in ("fixed", "pool") and sec:
        who += f"; backup: {nm(sec)}"
    elif rule not in ("round_robin",) and (prim or sec) and rule != "project":
        lines.append(("(if no one is found) " if rule in ("map", "field", "step_doer") else "") +
                     ", ".join(x for x in (nm(prim), ("backup: " + nm(sec)) if sec else "") if x))
    groups = {}
    for p in pds:
        src = str(p.get("doer_source") or "person").lower()
        if src in ("proposer_doer_map", "qs_maker_checker"):
            txt = f"as per the {map_label(p.get('doer_ref'))} map"
        elif src == "raiser":
            txt = "the raiser"
        else:
            pp = _codes(p.get("primary_emp_code"))
            ps = [c for c in _codes(p.get("secondary_emp_codes")) if c not in pp]
            txt = nm(pp) + (f"; backup: {nm(ps)}" if ps else "")
        if txt:
            groups.setdefault(txt, []).append(str(p.get("project_name") or "").strip())
    for txt, projs in groups.items():
        lines.append(f"{', '.join(projs)}: {txt}")
    if groups:
        if len(groups) == 1 and rule == "project" and not ref:
            who = f"{next(iter(groups))} (all listed projects)"
        elif len(groups) <= 2 and sum(len(v) for v in groups.values()) <= 3:
            who = "; ".join(f"{', '.join(p)}: {t}" for t, p in groups.items()) + \
                  (f"; other projects: as per the {map_label(ref)} map" if rule == "project" and ref else "")
        else:
            who = (who + "; " if rule != "project" else
                   (f"As per the {map_label(ref)} map; " if ref else "")) + \
                  f"project-wise for {sum(len(v) for v in groups.values())} projects (see table)"
    return who, lines


def engine_model(d, part=None, names=None):
    names = names or {}
    tc = d.get("tracker_config") or {}
    maps = tc.get("doer_maps") if isinstance(tc.get("doer_maps"), dict) else {}
    steps = {s["step_code"]: s for s in d["steps"]}
    order = [s["step_code"] for s in sorted(d["steps"], key=lambda s: (_int(s.get("sort"), 999), s["step_code"]))]
    titles = {c: str(steps[c].get("title") or c) for c in order}
    stop = next((c for c in order if steps[c].get("type") == "stop"), None)
    keep = set(part[2]) if part else None
    out = []
    for c in order:
        st = steps[c]
        typ = str(st.get("type") or "process").lower()
        if keep is not None and c not in keep and typ != "stop":
            continue
        decs = [x for x in d["decisions"] if x.get("step_code") == c]
        br = _branches(c, sorted(decs, key=lambda x: _int(x.get("sort"))), d["edges"], stop)
        pds = [p for p in d["project_doers"] if p.get("step_code") == c]
        title = str(st.get("title") or "").strip()
        work_start = typ == "start" and (decs or (title and title.strip().lower() not in ("start", "begin")))
        item = {"code": c, "title": title or c, "branches": br, "engine_type": typ}
        if typ == "stop":
            item.update(type="stop")
        elif typ == "start" and not work_start:
            item.update(type="start", title="START")
        else:
            who, lines = _who(st, pds, names, maps, titles)
            tat = tat_text(st)
            if typ == "start":
                rw = tat_text({**st, "tat_value": st.get("rework_tat_value") or st.get("tat_value"),
                               "tat_unit": st.get("rework_tat_unit") or st.get("tat_unit")})
                tat = "As & when required" + (f"; {rw.replace(' from reaching this step', '')} if returned"
                                              if rw else "")
                if str(st.get("doer_rule") or "").lower() in ("raiser", "", "fixed") and not st.get(
                        "primary_emp_code"):
                    who = "Raised by: " + _raised_by(d, names)
            if typ == "link":
                who = who or "System (automatic)"
                item["title"] = f"{title} - hands over to FMS {st.get('link_fms_key') or ''}".strip(" -")
            item.update(type="decision" if (typ == "decision" or len({b[0].lower() for b in br
                                                                       if b[1] in ("yes", "no")}) >= 2)
                        else "process", who=who, tat=tat, annex=lines, start=(typ == "start"))
        out.append(item)
    if keep is not None:
        present = {i["code"] for i in out}
        out = [i for i in out if i["type"] != "stop" or any(b[2] == i["code"] for j in out for b in j["branches"])]
        for i in out:
            i["branches"] = [b if (b[2] in present or b[2] is None) else (b[0], b[1], b[2], b[3], b[4], "outside")
                             for b in i["branches"]]
    return out


def legacy_model(d, names):
    pd = d.get("project_doers") or []
    out = []
    for s in d["steps"]:
        item = {"code": s["code"], "type": s["type"], "title": s["title"],
                "branches": [(lab, kind, to, "", False) for lab, kind, to in s.get("branches", [])]}
        if s["type"] not in ("start", "stop"):
            if s.get("who") == "project":
                who = "Project's Sales doer (see table); HOD: " + names.get("AR000623", "AR000623")
                lines = [f"{p}: {names.get(a, a)}" + (f"; HOD {names.get(h, h)}" if h else "") for p, a, h in pd]
            else:
                who, lines = ", ".join(names.get(c, c) for c in s.get("codes") or []), []
            item.update(who=who, tat=s.get("tat", ""), annex=lines, cite=s.get("cite", ""))
        out.append(item)
    return out


# ══════════════════════════════════════════════════════════════════════════
#  LAYOUT: order the steps along the main (Yes) path
# ══════════════════════════════════════════════════════════════════════════
_PREF = {"yes": 0, "plain": 1, "cond": 2, "back": 3, "no": 4, "cancel": 5}


def arrange(items):
    """Items in drawing order: START first, then a walk that follows each
    step's Yes / plain arrows before its No ones, stop steps last."""
    by = {i["code"]: i for i in items}
    starts = [i for i in items if i["type"] == "start" or i.get("start")]
    seen, out = set(), []

    def visit(c):
        if c in seen or c not in by or by[c]["type"] == "stop":
            return
        seen.add(c)
        out.append(by[c])
        for b in sorted(by[c]["branches"], key=lambda b: (_PREF.get(b[1], 9) if not b[3] else 2)):
            if b[2]:
                visit(b[2])

    for s in starts or items[:1]:
        visit(s["code"])
    out += [i for i in items if i["code"] not in seen and i["type"] != "stop"]
    stops = [i for i in items if i["type"] == "stop"]
    stops.sort(key=lambda s: 0 if any(b[2] == s["code"] and b[1] in ("yes", "plain") for i in out
                                      for b in i["branches"]) else 1)
    out += stops
    # a re-entry start step (the raiser's P1): a START pill above its box
    if out and out[0].get("start") and out[0]["type"] != "start":
        out.insert(0, {"code": "_START", "type": "start", "title": "START",
                       "branches": [("", "plain", out[0]["code"], "", False)]})
    return out


# ══════════════════════════════════════════════════════════════════════════
#  PDF (reportlab, A4, Alcove house style from pdf_report.py)
# ══════════════════════════════════════════════════════════════════════════
def _rl():
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    import pdf_report
    reg, bold = pdf_report._fonts()
    return colors, mm, pdf_report, reg, bold


def _colour(kind):
    colors, *_ = _rl()
    return colors.HexColor({"yes": "#2e7d32", "no": "#b23b3b", "cancel": "#7a7f87", "cond": "#1f8a8a",
                            "back": "#b23b3b"}.get(kind, "#13294b"))


def _branch_text(b, titles):
    label, kind, to, cond, remark = b[:5]
    outside = len(b) > 5
    lab = (label or ("Next" if kind == "plain" else kind.title())).upper()
    if cond:
        lab = f"{lab} ({cond})" if label else cond
    if kind == "cancel" or to is None:
        dest = "task cancelled" if kind == "cancel" else "task ends"
    else:
        t = titles.get(to, "")
        dest = f"{to}" + (f" ({t[:40]}{'...' if len(t) > 40 else ''})" if t and t != to else "") + \
            (" - other part" if outside else "")
    return f"{lab} → {dest}" + (" [remark needed]" if remark else "")


def _make_chart_flowables(items, avail_w, first_h, page_h):
    """Chart chunks (one Flowable per page) for one FMS."""
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.platypus import Flowable
    colors, mm, pdf_report, reg, bold = _rl()
    NAVY, GOLD, TEAL = pdf_report.NAVY, pdf_report.GOLD, pdf_report.TEAL
    lane_right = 27 * mm
    bx, bw = 30 * mm, min(96 * mm, avail_w - 74 * mm)
    cx = bx + bw / 2
    call_x = bx + bw + 5 * mm
    call_w = avail_w - call_x
    titles = {i["code"]: (i.get("title") or "") for i in items}
    # 1) measure
    for k, it in enumerate(items):
        nxt = items[k + 1]["code"] if k + 1 < len(items) else None
        straight = [b for b in it["branches"] if b[2] == nxt and nxt and b[1] != "cancel"]
        it["_straight"] = straight
        it["_other"] = [b for b in it["branches"] if b not in straight]
        it["_calls"] = [(b, simpleSplit(_branch_text(b, titles), reg, 6.8, call_w)) for b in it["_other"]]
        calls_h = sum(len(ls) * 8.2 + 3 for _, ls in it["_calls"])
        if it["type"] in ("start", "stop"):
            it["_lines"] = []
            it["_h"] = 9 * mm
            it["_txt"] = it["title"].upper() if it["type"] == "stop" else "START"
            it["_ow"] = min(max(40 * mm, stringWidth(it["_txt"], bold, 8.5) + 10 * mm), bw)
        else:
            inset = 7 * mm if it["type"] == "decision" else 3 * mm
            tw = bw - 2 * inset
            chip_w = len(it["code"]) * 5.2 + 8
            tl = simpleSplit(it["title"].upper(), bold, 8, tw - chip_w - 3)
            wl = simpleSplit("Who: " + (it.get("who") or "-"), reg, 7.2, tw)
            ml = simpleSplit("Time: " + (it.get("tat") or "not set"), reg, 7.2, tw)
            it["_lines"] = ([(bold, 8, ln, chip_w + 3) for ln in tl] + [(reg, 7.2, ln, 0) for ln in wl]
                            + [(reg, 7.2, ln, 0) for ln in ml])
            it["_h"] = max(sum(x[1] * 1.25 for x in it["_lines"]) + (9 if it["type"] == "decision" else 7),
                           11 * mm)
        it["_bh"] = it["_h"]                 # the shape itself
        it["_h"] = max(it["_h"], calls_h)    # its row (callouts beside it)
        lab = " / ".join(filter(None, ((b[0] or "") + (f" ({b[3]})" if b[3] else "") for b in straight)))
        it["_arrow_lab"] = simpleSplit(lab.upper(), reg, 6.5, 60 * mm) if lab else []
        it["_gap"] = max(8 * mm, len(it["_arrow_lab"]) * 7.5 + 5 * mm)

    # 2) paginate: each item gets (chunk, y_top within chunk measured from the top)
    chunks, cur, y, cap = [], [], 6 * mm, first_h
    for n, it in enumerate(items):
        need = it["_h"] + it["_gap"]
        if cur and y + it["_h"] + (2 if n == len(items) - 1 else 8) * mm > cap:
            chunks.append(cur)
            cur, y, cap = [], 8 * mm, page_h
        it["_chunk"], it["_y"] = len(chunks), y
        cur.append(it)
        y += need
    if cur:
        chunks.append(cur)
    pos = {it["code"]: it for it in items}

    class Chunk(Flowable):
        def __init__(self, its, height, idx, last):
            super().__init__()
            self.its, self.height, self.idx, self.last = its, height, idx, last
            self.width = avail_w

        def wrap(self, *_):
            return self.width, self.height

        def draw(self):
            c = self.canv
            H = self.height
            Y = lambda yt: H - yt  # noqa: E731 - top-based to canvas
            lanes = []            # [(y1, y2)] per lane
            for it in self.its:
                self._node(c, it, Y)
            for it in self.its:
                top, bot = Y(it["_y"]), Y(it["_y"] + it["_bh"])
                # straight arrow down to the next item
                if it["_straight"]:
                    nx = pos[it["_straight"][0][2]]
                    y0 = bot
                    if nx["_chunk"] == self.idx:
                        y1 = Y(nx["_y"])
                        self._arrow(c, cx, y0, cx, y1, _colour(it["_straight"][0][1]))
                    else:
                        y1 = 3 * mm
                        self._arrow(c, cx, y0, cx, y1, NAVY)
                        c.setFont(reg, 6.5)
                        c.setFillColor(NAVY)
                        c.drawString(cx + 3, y1 + 1, "continues on the next page")
                    c.setFont(reg, 6.5)
                    c.setFillColor(_colour(it["_straight"][0][1]))
                    for k, ln in enumerate(it["_arrow_lab"]):
                        c.drawString(cx + 4, y0 - 8 - k * 7.5, ln)
                # callouts on the right, and lane lines on the left
                cy = top - 2
                for b, ls in it["_calls"]:
                    col = _colour("back" if b[1] == "no" else b[1])
                    c.setStrokeColor(col)
                    c.setFillColor(col)
                    c.setLineWidth(0.6)
                    c.line(bx + bw + 0.5, cy - 4, call_x - 1, cy - 4)
                    c.setFont(reg, 6.8)
                    for k, ln in enumerate(ls):
                        c.drawString(call_x + 1, cy - 6.5 - k * 8.2, ln)
                    cy -= len(ls) * 8.2 + 3
                    tgt = pos.get(b[2]) if b[2] else None
                    if tgt is None or tgt["_chunk"] != self.idx or tgt is it:
                        continue
                    ya = (top + bot) / 2
                    yb = Y(tgt["_y"] + tgt["_bh"] / 2)
                    lo, hi = min(ya, yb), max(ya, yb)
                    lane = next((i for i, iv in enumerate(lanes)
                                 if all(hi < a - 4 or lo > b_ + 4 for a, b_ in iv)), None)
                    if lane is None:
                        if len(lanes) >= 6:
                            continue
                        lanes.append([])
                        lane = len(lanes) - 1
                    lanes[lane].append((lo, hi))
                    lx = lane_right - lane * 4 * mm
                    xa, xb = self._left(it), self._left(tgt)
                    p = c.beginPath()
                    p.moveTo(xa, ya)
                    p.lineTo(lx, ya)
                    p.lineTo(lx, yb)
                    p.lineTo(xb - 2.5, yb)
                    c.setDash(2, 1.5) if b[1] in ("no", "back") else c.setDash()
                    c.drawPath(p, stroke=1, fill=0)
                    c.setDash()
                    self._head(c, xb, yb, "right", col)
            if self.idx > 0:
                c.setFont(reg, 6.5)
                c.setFillColor(NAVY)
                c.drawString(cx + 3, H - 6 * mm, "continued from the previous page")
                self._arrow(c, cx, H - 2 * mm, cx, Y(self.its[0]["_y"]), NAVY)

        def _left(self, it):
            if it["type"] in ("start", "stop"):
                return cx - it["_ow"] / 2
            return bx

        def _head(self, c, x, y, d, col):
            c.setFillColor(col)
            p = c.beginPath()
            if d == "down":
                p.moveTo(x, y)
                p.lineTo(x - 2.4, y + 4.5)
                p.lineTo(x + 2.4, y + 4.5)
            else:
                p.moveTo(x, y)
                p.lineTo(x - 4.5, y + 2.4)
                p.lineTo(x - 4.5, y - 2.4)
            p.close()
            c.drawPath(p, stroke=0, fill=1)

        def _arrow(self, c, x0, y0, x1, y1, col):
            c.setStrokeColor(col)
            c.setLineWidth(0.8)
            c.line(x0, y0, x1, y1 + 4)
            self._head(c, x1, y1, "down", col)

        def _node(self, c, it, Y):
            top = Y(it["_y"])
            h = it["_bh"]
            c.setLineWidth(1)
            if it["type"] in ("start", "stop"):
                w = it["_ow"]
                c.setFillColor(TEAL if it["type"] == "start" else NAVY)
                c.roundRect(cx - w / 2, top - 9 * mm, w, 9 * mm, 4.5 * mm, stroke=0, fill=1)
                c.setFillColor(colors.white)
                c.setFont(bold, 8.5)
                txt = it["_txt"]
                while len(txt) > 4 and c.stringWidth(txt, bold, 8.5) > w - 6 * mm:
                    txt = txt[:-2] + "…"
                c.drawCentredString(cx, top - 5.8 * mm, txt)
                if it["type"] == "stop" and it["code"].upper() not in ("STOP", it["_txt"]):
                    c.setFillColor(NAVY)
                    c.setFont(reg, 6.5)
                    c.drawRightString(cx - w / 2 - 2, top - 5.6 * mm, it["code"])
                return
            dec = it["type"] == "decision"
            c.setStrokeColor(GOLD if dec else NAVY)
            c.setFillColor(colors.HexColor("#fff8e1") if dec else colors.HexColor("#f2f5f9"))
            if dec:
                k = 6 * mm
                p = c.beginPath()
                p.moveTo(bx, top - h / 2)
                p.lineTo(bx + k, top)
                p.lineTo(bx + bw - k, top)
                p.lineTo(bx + bw, top - h / 2)
                p.lineTo(bx + bw - k, top - h)
                p.lineTo(bx + k, top - h)
                p.close()
                c.drawPath(p, stroke=1, fill=1)
                inset = 7 * mm
            else:
                c.roundRect(bx, top - h, bw, h, 2.5, stroke=1, fill=1)
                inset = 3 * mm
            # step code chip
            chip = len(it["code"]) * 5.2 + 8
            ty = top - 4
            c.setFillColor(NAVY)
            c.roundRect(bx + inset, ty - 9.5, chip, 10, 2, stroke=0, fill=1)
            c.setFillColor(colors.white)
            c.setFont(bold, 7.5)
            c.drawCentredString(bx + inset + chip / 2, ty - 7, it["code"])
            yy = ty
            for font, size, ln, indent in it["_lines"]:
                yy -= size * 1.25
                c.setFont(font, size)
                c.setFillColor(NAVY if font == bold else colors.HexColor("#30343b"))
                c.drawString(bx + inset + indent, yy + 1.5, ln)

    return [Chunk(ch, min(first_h if i == 0 else page_h, max(x["_y"] + x["_h"] + x["_gap"] for x in ch) + 2 * mm),
                  i, i == len(chunks) - 1) for i, ch in enumerate(chunks)]


def build_pdf(sections):
    """sections: [{title, subtitle, raised_by, items, source_note}] -> PDF bytes."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import (KeepTogether, LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer,
                                    TableStyle)
    colors, mm, pdf_report, reg, bold = _rl()
    NAVY, GOLD = pdf_report.NAVY, pdf_report.GOLD
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm, topMargin=18 * mm,
                            bottomMargin=14 * mm, title="FMS flowchart",
                            author="Alcove Realty - Executive Assistant")
    W = A4[0] - doc.leftMargin - doc.rightMargin
    frame_h = A4[1] - doc.topMargin - doc.bottomMargin - 12
    st = {"t": ParagraphStyle("t", fontName=bold, fontSize=14, leading=17, textColor=NAVY),
          "s": ParagraphStyle("s", fontName=reg, fontSize=8, leading=10.5, textColor=colors.HexColor("#555b66")),
          "h": ParagraphStyle("h", fontName=bold, fontSize=10.5, leading=13, textColor=NAVY, spaceBefore=4,
                              spaceAfter=3),
          "c": ParagraphStyle("c", fontName=reg, fontSize=7.3, leading=9),
          "hc": ParagraphStyle("hc", fontName=bold, fontSize=7.5, leading=9, textColor=colors.white)}
    P = lambda t, s: Paragraph(escape(str(t or "")).replace("\n", "<br/>"), st[s])  # noqa: E731
    story = []
    for n, sec in enumerate(sections):
        if n:
            story.append(PageBreak())
        head = [P(sec["title"], "t"), Spacer(1, 2), P(sec["subtitle"], "s"),
                P("Raised by: " + (sec.get("raised_by") or "-"), "s"), Spacer(1, 3)]
        story += head
        items = sec["items"]
        head_h = sum(f.wrap(W, frame_h)[1] for f in head)
        chunks = _make_chart_flowables(items, W, frame_h - head_h - 8 * mm, frame_h - 4 * mm)
        for i, ch in enumerate(chunks):
            if i:
                story.append(PageBreak())
            story.append(ch)
        story.append(PageBreak())
        # step table
        titles = {i["code"]: i.get("title") or "" for i in items}
        rows = [[P(h, "hc") for h in ("Step", "What is done", "Who does it", "Time allowed", "Then")]]
        for it in items:
            if it["type"] in ("start", "stop"):
                continue
            who = it.get("who") or ""
            if it.get("annex"):
                who += "\n" + "\n".join(f"• {x}" for x in it["annex"])
            rows.append([P(it["code"], "c"), P(it["title"], "c"), P(who, "c"), P(it.get("tat") or "", "c"),
                         P("\n".join(_branch_text(b, titles) for b in it["branches"]), "c")])
        t = LongTable(rows, colWidths=[W * x for x in (0.08, 0.27, 0.30, 0.13, 0.22)], repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), NAVY), ("LINEBELOW", (0, 0), (-1, 0), 1.2, GOLD),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, pdf_report.ZEBRA]),
            ("GRID", (0, 1), (-1, -1), 0.25, colors.HexColor("#d5dae3")), ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5)]))
        story += [KeepTogether([P(f"{sec['title']}: steps in detail", "h"), Spacer(1, 2)]), t, Spacer(1, 5),
                  P(sec["source_note"], "s"),
                  P("Time is working time (10:00-18:30, Saturday to 16:30; Sundays and holidays skipped); "
                    "1 day = 8.5 working hours.", "s")]

    def frame(canvas, d):
        canvas.saveState()
        w, h = A4
        canvas.setFillColor(NAVY)
        canvas.rect(0, h - 11 * mm, w, 11 * mm, fill=1, stroke=0)
        canvas.setFillColor(GOLD)
        canvas.rect(0, h - 11.8 * mm, w, 0.8 * mm, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        canvas.setFont(bold, 10)
        canvas.drawString(14 * mm, h - 7.2 * mm, "ALCOVE REALTY")
        canvas.setFont(reg, 8.5)
        canvas.drawRightString(w - 14 * mm, h - 7.2 * mm, "FMS flowchart · current system setup")
        canvas.setFillColor(pdf_report.TEAL)
        canvas.setFont(reg, 7)
        canvas.drawString(14 * mm, 7 * mm, "Generated from the current system setup - not the signed copy. "
                                           "Internal use at Alcove Realty.")
        canvas.drawRightString(w - 14 * mm, 7 * mm, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=frame, onLaterPages=frame)
    return buf.getvalue()


# ══════════════════════════════════════════════════════════════════════════
#  TOOL
# ══════════════════════════════════════════════════════════════════════════
def _clean_requests(lst):
    out = []
    for x in lst if isinstance(lst, list) else [lst]:
        for part in re.split(r"[,;\n]+", str(x or "")):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out[:8]


def flowchart(scope, names_in, state):
    reqs = _clean_requests(names_in)
    if not reqs:
        raise tasks.ScopeError("Which FMS? Give its name.")
    cat = catalog()
    chosen, need, missing = [], [], []
    for r in reqs:
        how, got = resolve(r, cat)
        if how == "ok":
            if got["key"] not in [c["key"] for c in chosen]:
                chosen.append(got)
        elif how == "choose":
            need.append({"asked": r, "candidates": [{"fms_key": e["key"], "title": e["title"]} for e in got]})
        else:
            missing.append(r)
    if need or missing:
        return {"need_choice": need, "not_found": missing,
                "understood": [{"fms_key": e["key"], "title": e["title"]} for e in chosen],
                "note": "No PDF made yet. Ask which FMS they meant (list the candidates); for names not found, "
                        "suggest fms_catalog words. Then call flowchart_fms again with the fms_key(s)."}
    if len(state.setdefault("files", [])) >= 5:
        raise tasks.ScopeError("This reply already has 5 files; ask for the flowchart in a new message.")
    engine_keys = sorted({(e["part"][0] if e["part"] else e["key"]) for e in chosen if e["kind"] == "engine"})
    defs = read_engine(engine_keys)
    codes = set()
    for d in defs.values():
        for s in d["steps"]:
            codes |= set(_codes(s.get("primary_emp_code"), s.get("secondary_emp_codes")))
        for p in d["project_doers"]:
            codes |= set(_codes(p.get("primary_emp_code"), p.get("secondary_emp_codes")))
        codes |= set(_codes(*d.get("raisers") or []))
        for rule in (d.get("tracker_config") or {}).get("raise_when") or []:
            if isinstance(rule, dict):
                codes |= set(_codes(*(rule.get("raiser_in") or [])))
    for e in chosen:
        if e["kind"] == "legacy":
            L = LEGACY[e["key"]]
            for s in L["steps"]:
                codes |= set(s.get("codes") or [])
            for p in L.get("project_doers") or []:
                codes |= set(_codes(*p[1:]))
    names = people(codes)
    signed = set()
    if engine_keys:
        signed = {r["fms_key"] for r in tasks._q(
            "SELECT DISTINCT fms_key FROM alcovedb_2024.fms_signed_copy WHERE is_current = 1 AND fms_key IN ("
            + ",".join(_lit(k) for k in engine_keys) + ")", limit=50)}
    today = datetime.now().strftime("%d %b %Y, %H:%M")
    sections, summary = [], []
    for e in chosen:
        if e["kind"] == "engine":
            key = e["part"][0] if e["part"] else e["key"]
            d = defs.get(key)
            if not d or not d["steps"]:
                raise tasks.ScopeError(f"Could not read the definition of {e['title']} right now.")
            items = arrange(engine_model(d, e["part"], names))
            draft = str(d.get("status") or "").lower() != "published"
            sub = (f"fms_key {key} · version {d.get('current_version')}"
                   + (" · DRAFT (not live yet)" if draft else "")
                   + (f" · part of {d['title']}" if e["part"] else "")
                   + f" · generated {today} from the current system setup, not the signed copy")
            src = ("Source: the live FMS Engine definition (alcovedb_2024.fms_step / fms_edge / fms_step_decision "
                   "/ fms_step_project_doer)." + (" A signed flowchart is also on the portal." if key in signed
                                                   else ""))
            raised = _raised_by(d, names)
            has_signed = key in signed
        else:
            L = LEGACY[e["key"]]
            items = arrange(legacy_model(L, names))
            items.insert(0, {"code": "_START", "type": "start", "title": "START",
                             "branches": [("", "plain", items[0]["code"], "", False)]})
            sub = (f"Hard-coded in the portal (not on the FMS Engine) · generated {today} from the current "
                   "portal code, not the signed copy")
            src = f"Source: {L['source']}."
            raised, has_signed = L.get("raised_by", ""), False
        sections.append({"title": e["title"], "subtitle": sub, "raised_by": raised, "items": items,
                         "source_note": src})
        summary.append({"fms_key": e["key"], "title": e["title"], "steps": sum(
            1 for i in items if i["type"] not in ("start", "stop")), "signed_copy_exists": has_signed})
    pdf = build_pdf(sections)
    short = re.sub(r"[^A-Za-z0-9 &()-]+", " ", re.sub(r"^\s*FMS\s*-\s*", "", sections[0]["title"])).strip()[:60]
    fname = f"Flowchart - {short}{f' +{len(sections) - 1} more' if len(sections) > 1 else ''}.pdf"
    state["files"].append((pdf, fname, "application/pdf"))
    return {"queued": fname, "flowcharts": summary,
            "note": "The PDF goes out with your reply. Say it is generated from the current system setup, not "
                    "the signed copy" + ("; a signed copy also exists for " + ", ".join(
                        s["title"] for s in summary if s["signed_copy_exists"]) + " (send_signed_flowchart)"
                        if any(s["signed_copy_exists"] for s in summary) else "") + "."}


def run(scope, phone, name, args, state):
    if name == "flowchart_fms":
        return flowchart(scope, args.get("fms") or [], state)
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
