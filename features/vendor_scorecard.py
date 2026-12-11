"""
Vendor / contractor scorecard (read-only).

vendor_scorecard(name, project, period) gathers, for ONE vendor or
contractor, what the portal's own records say about them; vendor_compare
ranks a few of them (named, or found by trade) on the same measures.

Where the name lives (New Intrasite V2; the portal has no single vendor
master, so the name is matched in every place it is typed):
  * Registration FMS: fms_new_vendor_registration_2026.tasks.vendor_name
    (engine new_vendor_registration_fms, sql/fms_engine/10_new_vendor_
    registration_fms_definition.sql) and fms_new_contractor_registration_2026
    .tasks.contractor_name (10_new_contractor_registration_fms_definition.sql).
    Only name, type / category, "deals in" and the registration step are
    read: never mobile, e-mail, address, PAN / GST / MSME or bank fields.
  * Work orders: FMS - NEW WO / AMENDMENT REQUISITION (APP.py:1875-1877,
    "Work Order" menu): fms_amendment_requisition_all_project.tasks and
    fms_amendment_requisition_new_kolkata.tasks. contractor_name is entered
    at P10 "NEGOTIATE & FINALISE CONTRACTOR" (P7 on Triveni CAM), wo_number at
    P11 / P8 (10_wo_new_amendment_requisition_all_project_definition.sql:38,
    _triveni_cam_definition.sql). No WO value and no new / amendment flag is
    stored. The Contractor Finalization FMS has no contractor column
    (work_order_heading only), so it cannot be linked.
  * Bills: bill_erp_data.task_updates (erp_bill_data_tasks.py), one row per
    hand-off of an ERP bill token or a BWMS bill. BWMS rows carry the vendor
    in token_name as "<vendor> · Bill <no> · Rs <amount>"
    (erp_bill_data_tasks.py:675-680); ERP rows carry the ERP Token Name. Bill
    stage / pending rules = tasks.py BILL_* (APP.py PC_ERP_BILL_PENDING).
  * Deliveries: Gate In / Out (gate_in_out.gate_in_out, APP.py:19226):
    vendor_name, materials, Link-2 QC qc_status 'Accepted' / 'Rejected'
    (APP.py:20206-20212), po_no, GRN (Link-6 date_time6 = movement closed,
    APP.py:19009-19046).
  * Purchase orders: the Purchase FMS (fms_purchase_26.tasks) stores no
    vendor; POs are linked through the PO numbers on that vendor's gate
    entries.
  * Quality: QSH observations (qsh.qsh, APP.py:66380-66500) name the
    contractor (contractor_name); 'Approved' final approval = closed,
    round_no > 1 = re-opened after 'Not Approved' (APP.py:66919-66964).
    WO check-step returns (task_updates decision 'No') are the WO FMS's own
    quality returns.

Who may use it: the bot's full-access list, plus the portal's All Access
Admins FMS_VIEW_CANCEL_ONLY (APP.py:33201, is_fms_view_cancel_only :33346
"Grants see-everything"): they see every row of every source above (Gate
dashboard is_admin APP.py:19231, QSH _qsh_view_all APP.py:66446, every FMS).
Everyone else sees only rows they are party to on each source, so a
company-wide picture of a vendor is not something the portal shows them.
"""

import difflib
import re
import time

import tasks

NAME = "vendor_scorecard"
PROMPT = ("- Vendors / contractors (full access): vendor_scorecard for one vendor or contractor (work orders, "
          "bills and where they are stuck, gate deliveries + QC rejections, POs, QSH observations); "
          "vendor_compare ranks a few (named, or by trade like 'shuttering' / 'cement'). If the reply says "
          "ambiguous, ask the user which of the candidates they mean. Say plainly what is not linkable.")

# APP.py:33201 FMS_VIEW_CANCEL_ONLY (All Access Admins: see every task, gate entry, QSH ticket)
FMS_VIEW_CANCEL_ONLY = frozenset({"AR000623", "AR000773", "AR000367", "AR002251", "AR002252",
                                  "AR001982", "AR002219"})
DONE = ("Completed", "Cancelled", "Done", "Returned", "Canceled", "Stopped")
WO_DBS = (("fms_amendment_requisition_all_project", "wo_new_amendment_requisition_all_project", "All projects"),
          ("fms_amendment_requisition_new_kolkata", "wo_new_amendment_requisition_triveni_cam",
           "New Kolkata Triveni CAM"))
REG_SOURCES = (  # (src, table, name col, category cols)
    ("vendor_reg", "fms_new_vendor_registration_2026.tasks", "vendor_name", ("vendor_type", "deals_in")),
    ("contractor_reg", "fms_new_contractor_registration_2026.tasks", "contractor_name",
     ("contractor_category", "contractor_type", "deals_in")),
)
NAME_SOURCES = (  # (src, table, name column) searched for the name
    ("work_order", "fms_amendment_requisition_all_project.tasks", "contractor_name"),
    ("work_order", "fms_amendment_requisition_new_kolkata.tasks", "contractor_name"),
    ("gate", "gate_in_out.gate_in_out", "vendor_name"),
    ("qsh", "qsh.qsh", "contractor_name"),
    ("vendor_reg", "fms_new_vendor_registration_2026.tasks", "vendor_name"),
    ("contractor_reg", "fms_new_contractor_registration_2026.tasks", "contractor_name"),
)
_COLL = "COLLATE utf8mb4_general_ci"
_LEGAL = {"M", "S", "MS", "M/S", "PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "CO", "COMPANY", "INC", "P", "THE"}
MAX_COMPARE = 6
NOT_LINKABLE = [
    "WO value: not stored on Intrasite (the WO FMS keeps heading, contractor and WO number; the value is in "
    "the ERP).",
    "New WO vs amendment: no flag is stored; 'amendment_by_heading' only counts WO headings that say AMEND.",
    "Contractor Finalization FMS and the Labour / Material modification FMS: no contractor field, so their "
    "delays cannot be tied to a contractor.",
    "WO tasks before P10 (contractor finalised) have no contractor name yet.",
    "Purchase FMS: no vendor column; POs are linked only through PO numbers on the vendor's gate entries.",
    "ERP bill tokens: matched on the ERP Token Name text; BWMS bills on the vendor name BWMS sends. Bill "
    "amounts are known for BWMS bills only.",
]

_cache = {}
_refused = set()          # name sources the login may not read (learned at run time)


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def may_use(scope):
    mine = {scope.me.get("emp_code"), *scope.me.get("aliases", [])}
    return bool(scope.all_access or {str(c or "").strip().upper() for c in mine} & FMS_VIEW_CANCEL_ONLY)


# ── text helpers ────────────────────────────────────────────────────────────
def _s(text, n=120):
    """A MySQL string literal (run_query has no binding): control chars
    dropped, backslash and quote escaped, so it is safe with or without
    NO_BACKSLASH_ESCAPES."""
    t = re.sub(r"[\x00-\x1f\x7f]", "", str(text or ""))[:n]
    return "'" + t.replace("\\", "\\\\").replace("'", "''") + "'"


def _words(text):
    return [w for w in re.sub(r"[^A-Za-z0-9&]", " ", str(text or "")).upper().split()]


def _key(name):
    """Name without legal suffixes / punctuation: 'M/s. ABC Infra Pvt. Ltd.' -> 'ABC INFRA'."""
    w = [x for x in re.sub(r"[^A-Za-z0-9]", " ", str(name or "")).upper().split() if x not in _LEGAL]
    return " ".join(w)


def _like_words(text):
    """Search words: >= 3 characters, legal suffixes dropped, at most 4."""
    out = [w for w in _key(text).split() if len(w) >= 3]
    return out[:4]


def _t(expr):
    return f"CONVERT({expr} USING utf8mb4) {_COLL}"


def _num(v):
    try:
        f = float(v)
        return int(f) if f == int(f) else round(f, 2)
    except (TypeError, ValueError):
        return None


def _fmt(v):
    d = tasks._d(v)
    if not d:
        return None
    return d.strftime("%d %b %Y") if (d.hour, d.minute) == (0, 0) else d.strftime("%d %b %Y %H:%M")


def _days(a, b):
    if not a or not b:
        return None
    return round((b - a).total_seconds() / 86400, 1)


def _dur(since):
    if not since:
        return None
    sec = int((tasks.now() - since).total_seconds())
    if sec < 0:
        return None
    d, h = sec // 86400, sec % 86400 // 3600
    return f"{d}d {h}h" if d else f"{h}h"


def _proj_sql(col, project):
    w = [x for x in re.sub(r"[^A-Za-z0-9]", " ", str(project or "")).split() if len(x) >= 2]
    if not w:
        return ""
    return " AND " + " AND ".join(f"{_t(col)} LIKE {_s('%' + x + '%')}" for x in w[:3])


def _period_sql(col, a, b):
    if not a:
        return ""
    return f" AND {col} BETWEEN '{a:%Y-%m-%d} 00:00:00' AND '{b:%Y-%m-%d} 23:59:59'"


def _window(period):
    from features import insights
    return insights.window(period, default="this_fy", max_days=1500)


# ── name resolution ─────────────────────────────────────────────────────────
def _candidates_sql(words, sources=NAME_SOURCES):
    parts = []
    for src, table, col in sources:
        cond = " OR ".join(f"{_t(col)} LIKE {_s('%' + w + '%')}" for w in words)
        parts.append(f"SELECT '{src}' AS src, {_t(col)} AS name, COUNT(*) AS n FROM {table} "
                     f"WHERE {col} IS NOT NULL AND ({cond}) GROUP BY {_t(col)}")
    return " UNION ALL ".join(parts)


def _candidate_rows(words):
    """Distinct names (with source and record count) matching any word. One
    UNION; if a schema is refused, per source, skipping the refused ones."""
    srcs = tuple(s for s in NAME_SOURCES if s[1] not in _refused)
    try:
        return tasks._q(_candidates_sql(words, srcs), limit=1500), sorted(_refused)
    except Exception:  # noqa: BLE001 - one unreadable schema should not hide the rest
        rows, skipped = [], set(_refused)
        for s in srcs:
            try:
                rows += tasks._q(_candidates_sql(words, (s,)), limit=400)
            except Exception as e:  # noqa: BLE001
                skipped.add(s[1])
                if "access" in str(e).lower():
                    _refused.add(s[1])          # e.g. qsh.qsh over MCP: skip it next time
        return rows, sorted(skipped)


def _clusters(rows):
    """{key: {"names": set(raw), "seen_in": {src: records}}}."""
    out = {}
    for r in rows:
        raw = re.sub(r"\s+", " ", str(r.get("name") or "")).strip()
        k = _key(raw)
        if not k:
            continue
        c = out.setdefault(k, {"names": set(), "seen_in": {}})
        c["names"].add(raw)
        c["seen_in"][r.get("src")] = c["seen_in"].get(r.get("src"), 0) + int(r.get("n") or 0)
    return out


def _score(qkey, key):
    q, k = qkey.split(), key.split()
    s = difflib.SequenceMatcher(None, qkey, key).ratio()
    if q and all(any(w == x or (len(w) >= 3 and x.startswith(w))          # 'Infra' -> INFRASTRUCTURE
                     or (len(w) >= 4 and difflib.SequenceMatcher(None, w, x).ratio() >= 0.85)
                     for x in k) for w in q):
        s = max(s, 0.86 + 0.1 * len(q) / max(len(k), 1))
    return round(min(s, 1.0), 3)


def _display(c):
    return sorted(c["names"], key=lambda n: (-sum(1 for ch in n if ch.isupper()), len(n)))[0]


def resolve(name):
    """('ok', cluster) | ('ambiguous', [candidates]) | raises ScopeError."""
    words = _like_words(name)
    if not words:
        raise tasks.ScopeError("Give the vendor / contractor name (at least 3 letters of a word).")
    rows, skipped = _candidate_rows(words)
    qkey = _key(name)
    scored = []
    for k, c in _clusters(rows).items():
        s = _score(qkey, k)
        if s >= 0.75:
            scored.append((s, sum(c["seen_in"].values()), k, c))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    if not scored:
        raise tasks.ScopeError(f"No vendor or contractor named like '{name}' in the work orders, gate entries, "
                               "QSH observations or vendor / contractor registrations."
                               + (f" (Not readable now: {', '.join(skipped)}.)" if skipped else ""))
    exact = [x for x in scored if x[2] == qkey]
    top = scored[0]
    if exact and (len(scored) == 1 or exact[0][0] >= scored[1][0]):
        pick = exact[0]
    elif top[0] >= 0.9 and (len(scored) == 1 or scored[1][0] <= top[0] - 0.08):
        pick = top
    else:
        return "ambiguous", [{"name": _display(c), "spellings": sorted(c["names"])[:4],
                              "records": c["seen_in"], "match": s} for s, _, k, c in scored[:8]]
    s, _, k, c = pick
    out = {"key": k, "name": _display(c), "names": sorted(c["names"]), "seen_in": c["seen_in"],
           "skipped_sources": skipped}
    others = [_display(x[3]) for x in scored if x[2] != k][:4]
    if others:
        out["also_similar"] = others
    return "ok", out


# ── sections (each takes {label: set(raw names)} and answers per label) ─────
def _tag(groups, raw):
    k = _key(raw)
    for label, names in groups.items():
        if k in {_key(n) for n in names}:
            return label
    return None


def _in_names(groups):
    names = sorted({n for ns in groups.values() for n in ns})[:60]
    return ",".join(_s(n) for n in names) or "''"


def _section(fn, *a):
    try:
        return fn(*a)
    except tasks.ScopeError:
        raise
    except Exception as e:  # noqa: BLE001 - one unreadable source must not sink the scorecard
        msg = str(e)
        if "access" in msg.lower() or "denied" in msg.lower():
            why = "this source is not readable from the bot's database login"
        elif "max_questions" in msg or "rate" in msg.lower():
            why = "the database query limit was reached; try again in a few minutes"
        else:
            why = "the source could not be read just now"
        return {"_error": why}


def _step_titles():
    def load():
        keys = ",".join(_s(k) for _, k, _ in WO_DBS)
        rows = tasks._q("SELECT d.fms_key, s.step_code, s.title FROM alcovedb_2024.fms_step s "
                        "JOIN alcovedb_2024.fms_definition d ON d.fms_id = s.fms_id "
                        "AND s.version = d.current_version "
                        f"WHERE d.fms_key IN ({keys}) AND COALESCE(s.is_view,1) = 1", limit=300)
        return {(r.get("fms_key"), r.get("step_code")): (r.get("title") or "").strip() for r in rows}
    try:
        return _cached("wo_titles", 3600, load)
    except Exception:  # noqa: BLE001
        return {}


def _registration(groups):
    out = {g: [] for g in groups}
    for src, table, col, cats in REG_SOURCES:
        rows = tasks._q(f"SELECT {col} AS name, {', '.join(cats)}, current_stage, status, created_at, is_view "
                        f"FROM {table} WHERE {_t(col)} IN ({_in_names(groups)}) ORDER BY task_id DESC",
                        database=table.split(".")[0], limit=40)
        for r in rows:
            g = _tag(groups, r.get("name"))
            if not g:
                continue
            st = (r.get("status") or "").strip()
            stage = (r.get("current_stage") or "").strip()
            state = ("Cancelled" if str(r.get("is_view")) in ("0", "False")
                     else "Registered" if st in DONE or stage in ("STOP", "Completed", "Done")
                     else f"In registration (step {stage})" if stage else st or "Pending")
            out[g].append({k: v for k, v in {
                "as": "Vendor" if src == "vendor_reg" else "Contractor",
                "category": " / ".join(str(r.get(c)).strip() for c in cats if r.get(c)) or None,
                "registration": state, "raised_on": _fmt(r.get("created_at"))}.items() if v})
    return out


def _work_orders(groups, project, a, b):
    titles = _step_titles()
    now = tasks.now()
    per = {g: {"wo": [], "returns": 0, "returns_by_step": {}} for g in groups}
    for db, key, label in WO_DBS:
        rows = tasks._q(
            f"SELECT t.task_id, t.task_name, t.wo_heading, t.wo_number, t.contractor_name, t.project, "
            f"t.current_stage, t.status, t.planned_end_time, t.created_at, t.is_view, "
            f"alcovedb_2024.emp_name(t.actual_emp_id) AS doer FROM {db}.tasks t "
            f"WHERE {_t('t.contractor_name')} IN ({_in_names(groups)})"
            f"{_proj_sql('t.project', project)}{_period_sql('t.created_at', a, b)} "
            "ORDER BY t.task_id DESC", database=db, limit=400)
        ids = {}
        for r in rows:
            g = _tag(groups, r.get("contractor_name"))
            if not g:
                continue
            ids[int(r["task_id"])] = g
            st, stage = (r.get("status") or "").strip(), (r.get("current_stage") or "").strip()
            cancelled = str(r.get("is_view")) in ("0", "False") or st in ("Cancelled", "Canceled")
            done = not cancelled and (st in DONE or stage in ("STOP", "Completed", "Done"))
            x = {"fms": label, "task_id": int(r["task_id"]),
                 "heading": (r.get("wo_heading") or r.get("task_name") or "").strip()[:90],
                 "wo_number": (str(r.get("wo_number") or "").strip() or None), "project": r.get("project"),
                 "state": "Cancelled" if cancelled else "Completed" if done else "Open",
                 "raised": _fmt(r.get("created_at"))}
            if x["state"] == "Open":
                x["step"] = f"{stage} {titles.get((key, stage), '')}".strip()
                x["with"] = r.get("doer")
                p = tasks._d(r.get("planned_end_time"))
                if p and p < now:
                    x["overdue_by"] = _dur(p)
            per[g]["wo"].append({k: v for k, v in x.items() if v not in (None, "")})
        if ids:
            ret = tasks._q(f"SELECT task_id, from_stage, COUNT(*) AS n FROM {db}.task_updates "
                           f"WHERE task_id IN ({','.join(map(str, ids))}) AND decision = 'No' "
                           "GROUP BY task_id, from_stage", database=db, limit=500)
            for r in ret:
                g = ids.get(int(r["task_id"]))
                if g:
                    n = int(r.get("n") or 0)
                    step = f"{r.get('from_stage')} {titles.get((key, r.get('from_stage')), '')}".strip()[:70]
                    per[g]["returns"] += n
                    per[g]["returns_by_step"][step] = per[g]["returns_by_step"].get(step, 0) + n
    out = {}
    for g, d in per.items():
        wo = d["wo"]
        overdue = [w for w in wo if w.get("overdue_by")]
        out[g] = {"count": len(wo), "with_wo_number": sum(1 for w in wo if w.get("wo_number")),
                  "open": sum(1 for w in wo if w["state"] == "Open"),
                  "completed": sum(1 for w in wo if w["state"] == "Completed"),
                  "cancelled": sum(1 for w in wo if w["state"] == "Cancelled"),
                  "amendment_by_heading": sum(1 for w in wo if "AMEND" in (w.get("heading") or "").upper()),
                  "value": "not stored on Intrasite",
                  "overdue_open_steps": len(overdue), "overdue": overdue[:8],
                  "check_step_returns": d["returns"], "returns_by_step": d["returns_by_step"],
                  "recent": wo[:8]}
    return out


def _bills(groups, project, a, b):
    """bill_erp_data.task_updates rows whose token name carries the vendor's name."""
    names = sorted({n for ns in groups.values() for n in ns}, key=len)[:12]
    cond = " OR ".join(f"{_t('t.token_name')} LIKE {_s('%' + n + '%')}" for n in names)
    rows = tasks._q(
        f"SELECT t.transaction_id, t.token_id, t.token_type, t.project, t.token_created_date, t.tdate, "
        f"t.token_name, TRIM(t.token_description) AS bill_desc, t.to_user_category AS stage, t.planned_time, "
        f"t.actual_time, t.status_description, IF({tasks.BILL_PENDING}, 1, 0) AS is_open "
        f"FROM bill_erp_data.task_updates t WHERE t.is_view = 1 AND {tasks.BILL_NOT_GODOWN} AND ({cond})"
        f"{_proj_sql('t.project', project)}{_period_sql('t.token_created_date', a, b)} "
        "ORDER BY t.tdate", database="bill_erp_data", limit=4000)
    keys_by_group = {g: {_key(n) for n in ns} for g, ns in groups.items()}
    bills = {}
    for r in rows:
        tn = str(r.get("token_name") or "")
        bwms = int(str(r.get("transaction_id") or 0)) >= tasks.BWMS_BASE
        # BWMS: "<vendor> · Bill <no> · Rs <amount>"; ERP: the Token Name as typed in the ERP
        vend = tn.split("·")[0] if bwms else tn
        vk = _key(vend)
        g = next((g for g, ks in keys_by_group.items() if any(k and f" {k} " in f" {vk} " for k in ks)), None)
        if not g:
            continue
        desc = re.sub(r"\s+", " ", str(r.get("bill_desc") or "")).strip()
        bk = ("B:" + desc) if bwms else ("E:" + str(r.get("token_id")))
        b_ = bills.setdefault((g, bk), {"group": g, "source": "BWMS" if bwms else "ERP", "bill": desc or bk[2:],
                                       "project": r.get("project"), "created": tasks._d(r.get("token_created_date")),
                                       "rows": [], "amount": None})
        m = re.search(r"Rs\s*([\d,]+(?:\.\d+)?)", tn) if bwms else None
        if m:
            b_["amount"] = _num(m.group(1).replace(",", ""))
        b_["rows"].append(r)
    now = tasks.now()
    out = {g: {"bills": 0, "value_bwms": 0, "with_amount": 0, "completed": 0, "open": 0,
               "days_to_complete": [], "open_by_stage": {}, "stuck": []} for g in groups}
    for b_ in bills.values():
        o = out[b_["group"]]
        o["bills"] += 1
        if b_["amount"] is not None:
            o["value_bwms"] += b_["amount"]
            o["with_amount"] += 1
        open_rows = [r for r in b_["rows"] if str(r.get("is_open")) in ("1", "True")]
        if open_rows:
            cur = open_rows[-1]
            o["open"] += 1
            stage = (cur.get("stage") or "?").strip()
            o["open_by_stage"][stage] = o["open_by_stage"].get(stage, 0) + 1
            p = tasks._d(cur.get("planned_time"))
            if p and p < now:
                o["stuck"].append({"bill": b_["bill"], "source": b_["source"], "project": b_["project"],
                                   "at": stage, "since": _fmt(cur.get("tdate")), "overdue_by": _dur(p),
                                   **({"amount": b_["amount"]} if b_["amount"] is not None else {})})
        else:
            done = [tasks._d(r.get("actual_time")) for r in b_["rows"] if r.get("actual_time")]
            if done:
                o["completed"] += 1
                d = _days(b_["created"], max(done))
                if d is not None and d >= 0:
                    o["days_to_complete"].append(d)
    res = {}
    for g, o in out.items():
        dd = o.pop("days_to_complete")
        o["avg_days_token_to_complete"] = round(sum(dd) / len(dd), 1) if dd else None
        o["stuck"].sort(key=lambda x: x.get("since") or "")
        o["stuck_count"] = len(o["stuck"])
        o["stuck"] = o["stuck"][:10]
        if not o["with_amount"]:
            o.pop("value_bwms")
        res[g] = o
    return res


def _deliveries(groups, project, a, b):
    rows = tasks._q(
        "SELECT g.task_id, g.project, g.vendor_name, g.materials, g.timestamp, g.gate_in_stamp_time, "
        "g.qc_status, g.qc_datetime, g.po_no, g.grn_id, g.date_time6, g.deficiency, g.reason "
        f"FROM gate_in_out.gate_in_out g WHERE {_t('g.vendor_name')} IN ({_in_names(groups)})"
        f"{_proj_sql('g.project', project)}{_period_sql('COALESCE(g.gate_in_stamp_time, g.timestamp)', a, b)} "
        "ORDER BY g.task_id DESC", database="gate_in_out", limit=2000)
    out = {g: {"gate_entries": 0, "qc_accepted": 0, "qc_rejected": 0, "qc_not_done": 0, "open_movements": 0,
               "by_project": {}, "materials": {}, "rejected": [], "po_nos": set(), "last": None} for g in groups}
    for r in rows:
        g = _tag(groups, r.get("vendor_name"))
        if not g:
            continue
        o = out[g]
        o["gate_entries"] += 1
        qc = (r.get("qc_status") or "").strip()
        if qc == "Accepted":
            o["qc_accepted"] += 1
        elif qc == "Rejected":
            o["qc_rejected"] += 1
            if len(o["rejected"]) < 6:
                o["rejected"].append({k: v for k, v in {
                    "gate_id": r.get("task_id"), "material": (r.get("materials") or "")[:60],
                    "project": r.get("project"), "on": _fmt(r.get("qc_datetime") or r.get("gate_in_stamp_time")),
                    "reason": (str(r.get("reason") or r.get("deficiency") or "").strip()[:100] or None)}.items() if v})
        else:
            o["qc_not_done"] += 1
        if not r.get("date_time6"):
            o["open_movements"] += 1
        p = (r.get("project") or "?").strip()
        o["by_project"][p] = o["by_project"].get(p, 0) + 1
        m = (r.get("materials") or "").strip()[:50]
        if m:
            o["materials"][m] = o["materials"].get(m, 0) + 1
        po = str(r.get("po_no") or "").strip()
        if po and po.lower() not in ("na", "n/a", "no", "-", "0"):
            o["po_nos"].add(po)
        t = tasks._d(r.get("gate_in_stamp_time") or r.get("timestamp"))
        if t and (not o["last"] or t > o["last"]):
            o["last"] = t
    for o in out.values():
        checked = o["qc_accepted"] + o["qc_rejected"]
        o["qc_rejection_pct"] = round(100 * o["qc_rejected"] / checked, 1) if checked else None
        o["materials"] = dict(sorted(o["materials"].items(), key=lambda x: -x[1])[:6])
        o["last_delivery"] = _fmt(o.pop("last"))
        o["po_nos"] = sorted(o["po_nos"])
    return out


def _purchase(po_by_group):
    allpo = sorted({p for ps in po_by_group.values() for p in ps})[:80]
    if not allpo:
        return {g: None for g in po_by_group}
    rows = tasks._q(
        "SELECT t.task_id, t.po_no, t.material_name, t.project, t.current_stage, t.status, t.po_delivery_date, "
        "t.po_revised_delivery_date, t.planned_end_time, t.is_view FROM fms_purchase_26.tasks t "
        f"WHERE TRIM(t.po_no) IN ({','.join(_s(p, 60) for p in allpo)})", database="fms_purchase_26", limit=400)
    now = tasks.now()
    out = {}
    for g, pos in po_by_group.items():
        mine = [r for r in rows if str(r.get("po_no") or "").strip() in pos]
        items, late = [], 0
        for r in mine:
            st, stage = (r.get("status") or "").strip(), (r.get("current_stage") or "").strip()
            done = st in DONE or stage in ("STOP", "Completed", "Done") or str(r.get("is_view")) in ("0", "False")
            due = tasks._d(r.get("po_revised_delivery_date") or r.get("po_delivery_date"))
            x = {"po_no": r.get("po_no"), "task_id": r.get("task_id"), "material": r.get("material_name"),
                 "project": r.get("project"), "state": "Closed" if done else f"Open at {stage}",
                 "delivery_due": _fmt(due)}
            if not done and due and due < now:
                x["delivery_overdue_by"] = _dur(due)
                late += 1
            items.append({k: v for k, v in x.items() if v not in (None, "")})
        out[g] = {"po_nos_on_gate_entries": len(pos), "found_in_purchase_fms": len({i["po_no"] for i in items}),
                  "open": sum(1 for i in items if i["state"] != "Closed"), "delivery_overdue": late,
                  "items": items[:10]}
    return out


def _qsh(groups, project, a, b):
    rows = tasks._q(
        "SELECT q.id, q.type, q.plot, q.tower, q.contractor_name, q.observation_date, q.final_approval, "
        f"q.actual_date, q.round_no FROM qsh.qsh q WHERE {_t('q.contractor_name')} IN ({_in_names(groups)})"
        f"{_proj_sql('q.plot', project)}{_period_sql('q.observation_date', a, b)} ORDER BY q.id DESC",
        database="qsh", limit=1000)
    out = {g: {"observations": 0, "closed": 0, "open": 0, "reopened": 0, "by_type": {}, "open_items": []}
           for g in groups}
    for r in rows:
        g = _tag(groups, r.get("contractor_name"))
        if not g:
            continue
        o = out[g]
        o["observations"] += 1
        t = (r.get("type") or "?").strip()
        o["by_type"][t] = o["by_type"].get(t, 0) + 1
        try:
            if int(r.get("round_no") or 1) > 1:
                o["reopened"] += 1
        except (TypeError, ValueError):
            pass
        if (r.get("final_approval") or "").strip() == "Approved":
            o["closed"] += 1
        else:
            o["open"] += 1
            if len(o["open_items"]) < 5:
                o["open_items"].append({k: v for k, v in {
                    "id": r.get("id"), "type": t, "where": " / ".join(str(x) for x in (r.get("plot"), r.get("tower"))
                                                                     if x),
                    "observed": _fmt(r.get("observation_date"))}.items() if v})
    return out


def _collect(groups, project, a, b):
    sec = {"registration": _section(_registration, groups),
           "work_orders": _section(_work_orders, groups, project, a, b),
           "bills": _section(_bills, groups, project, a, b),
           "deliveries": _section(_deliveries, groups, project, a, b),
           "qsh_observations": _section(_qsh, groups, project, a, b)}
    dl = sec["deliveries"]
    if "_error" not in dl:
        sec["purchase_orders"] = _section(_purchase, {g: set(dl[g]["po_nos"]) for g in groups})
    else:
        sec["purchase_orders"] = {"_error": "needs the gate entries (PO numbers), which could not be read"}
    per = {}
    for g in groups:
        per[g] = {}
        for k, v in sec.items():
            per[g][k] = v if "_error" in v else v.get(g)
    return per


# ── tools ───────────────────────────────────────────────────────────────────
def scorecard(scope, name, project="", period=""):
    a, b, plabel = _window(period)
    status, res = resolve(name)
    if status == "ambiguous":
        return {"ambiguous": True, "asked": name, "candidates": res,
                "ask": "Several vendors / contractors match. Ask the user which one they mean (give the names)."}
    groups = {res["name"]: set(res["names"])}
    per = _collect(groups, project, a, b)[res["name"]]
    d = per.get("deliveries") or {}
    if isinstance(d, dict) and "po_nos" in d:
        d["po_nos"] = d["po_nos"][:15]
    out = {"vendor": res["name"], "matched_spellings": res["names"], "found_in": res["seen_in"],
           "period": plabel, **({"project": project} if project else {}), **per,
           "not_linkable": NOT_LINKABLE,
           "visible": "full portal view (full access / All Access Admins)"}
    if res.get("also_similar"):
        out["also_similar_names"] = res["also_similar"]
    if res.get("skipped_sources"):
        out["sources_not_read"] = res["skipped_sources"]
    return out


def _trade_names(trade, project):
    """Vendor / contractor names for a trade: registration category / deals in,
    WO headings and gate materials that mention it."""
    w = _like_words(trade) or [x for x in _words(trade) if len(x) >= 3][:3]
    if not w:
        raise tasks.ScopeError("Give the trade or material (e.g. shuttering, plumbing, cement).")

    def like(cols):
        return " OR ".join(f"{_t(c)} LIKE {_s('%' + x + '%')}" for c in cols for x in w)
    parts = [
        f"SELECT {_t('vendor_name')} AS name, COUNT(*) AS n FROM fms_new_vendor_registration_2026.tasks "
        f"WHERE vendor_name IS NOT NULL AND ({like(('vendor_type', 'deals_in'))}) GROUP BY {_t('vendor_name')}",
        f"SELECT {_t('contractor_name')}, COUNT(*) FROM fms_new_contractor_registration_2026.tasks "
        f"WHERE contractor_name IS NOT NULL AND ({like(('contractor_category', 'deals_in'))}) "
        f"GROUP BY {_t('contractor_name')}",
        f"SELECT {_t('contractor_name')}, COUNT(*) FROM fms_amendment_requisition_all_project.tasks "
        f"WHERE contractor_name IS NOT NULL AND ({like(('wo_heading',))}){_proj_sql('project', project)} "
        f"GROUP BY {_t('contractor_name')}",
        f"SELECT {_t('vendor_name')}, COUNT(*) FROM gate_in_out.gate_in_out "
        f"WHERE vendor_name IS NOT NULL AND ({like(('materials',))}){_proj_sql('project', project)} "
        f"GROUP BY {_t('vendor_name')}",
    ]
    rows = tasks._q(" UNION ALL ".join(parts), limit=1500)
    agg = {}
    for r in rows:
        raw = re.sub(r"\s+", " ", str(r.get("name") or "")).strip()
        k = _key(raw)
        if len(k) < 3:
            continue
        c = agg.setdefault(k, {"names": set(), "n": 0})
        c["names"].add(raw)
        c["n"] += int(r.get("n") or 0)
    top = sorted(agg.values(), key=lambda c: -c["n"])[:MAX_COMPARE]
    return [({"name": _display(c), "names": sorted(c["names"])}) for c in top]


# measure, direction (+1 higher is better / -1 lower is better), getter
def _m_bills_days(p):
    b = p.get("bills") or {}
    return b.get("avg_days_token_to_complete") if "_error" not in b else None


def _m_stuck_share(p):
    b = p.get("bills") or {}
    if "_error" in b or not b.get("bills"):
        return None
    return round(100 * b.get("stuck_count", 0) / b["bills"], 1)


def _m_wo_overdue(p):
    w = p.get("work_orders") or {}
    if "_error" in w or not w.get("open"):
        return None
    return round(100 * w["overdue_open_steps"] / w["open"], 1)


def _m_wo_returns(p):
    w = p.get("work_orders") or {}
    if "_error" in w or not w.get("count"):
        return None
    return round(w["check_step_returns"] / w["count"], 2)


def _m_qc(p):
    d = p.get("deliveries") or {}
    return d.get("qc_rejection_pct") if "_error" not in d else None


def _m_qsh_open(p):
    q = p.get("qsh_observations") or {}
    if "_error" in q or not q.get("observations"):
        return None
    return round(100 * q["open"] / q["observations"], 1)


MEASURES = [
    ("avg_days_token_to_complete (bills)", -1, _m_bills_days),
    ("stuck_bills_pct", -1, _m_stuck_share),
    ("open_wo_overdue_pct", -1, _m_wo_overdue),
    ("wo_check_returns_per_wo", -1, _m_wo_returns),
    ("gate_qc_rejection_pct", -1, _m_qc),
    ("qsh_open_pct", -1, _m_qsh_open),
]


def compare(scope, names=None, trade="", project="", period=""):
    a, b, plabel = _window(period)
    names = [str(n).strip() for n in (names or []) if str(n or "").strip()]
    unresolved, groups = [], {}
    if names:
        if len(names) > MAX_COMPARE:
            raise tasks.ScopeError(f"Compare at most {MAX_COMPARE} vendors at a time.")
        for n in names:
            try:
                status, res = resolve(n)
            except tasks.ScopeError as e:
                unresolved.append({"asked": n, "problem": str(e)})
                continue
            if status == "ambiguous":
                unresolved.append({"asked": n, "ambiguous": True, "candidates": [c["name"] for c in res]})
                continue
            groups.setdefault(res["name"], set()).update(res["names"])
    elif trade:
        for c in _trade_names(trade, project):
            groups[c["name"]] = set(c["names"])
    else:
        raise tasks.ScopeError("Name the vendors to compare, or a trade / material.")
    if unresolved and any(u.get("ambiguous") for u in unresolved) and len(groups) < 2:
        return {"ambiguous": True, "unresolved": unresolved,
                "ask": "Some names match several vendors: ask the user which ones they mean."}
    if len(groups) < 2:
        raise tasks.ScopeError("Need at least two vendors that can be found to compare."
                               + (f" Not found: {', '.join(u['asked'] for u in unresolved)}." if unresolved else ""))
    per = _collect(groups, project, a, b)
    rows, ranks = [], {g: [] for g in groups}
    for label, direction, fn in MEASURES:
        vals = {g: fn(per[g]) for g in groups}
        have = [(v, g) for g, v in vals.items() if v is not None]
        order = sorted(have, key=lambda x: x[0] * -direction)
        for i, (_, g) in enumerate(order, 1):
            ranks[g].append(i)
        rows.append({"measure": label, "better": "lower", **{g: vals[g] for g in groups}})
    table = []
    for g in groups:
        p = per[g]
        w, bl, d, q = (p.get(k) or {} for k in ("work_orders", "bills", "deliveries", "qsh_observations"))
        table.append({k: v for k, v in {
            "vendor": g,
            "overall_rank_score": round(sum(ranks[g]) / len(ranks[g]), 2) if ranks[g] else None,
            "measures_ranked": len(ranks[g]),
            "work_orders": w.get("count"), "wo_overdue_open_steps": w.get("overdue_open_steps"),
            "wo_check_returns": w.get("check_step_returns"),
            "bills": bl.get("bills"), "bills_open": bl.get("open"), "bills_stuck": bl.get("stuck_count"),
            "avg_days_token_to_complete": bl.get("avg_days_token_to_complete"),
            "bwms_bill_value": bl.get("value_bwms"),
            "gate_entries": d.get("gate_entries"), "gate_qc_rejection_pct": d.get("qc_rejection_pct"),
            "qsh_observations": q.get("observations"), "qsh_open": q.get("open")}.items() if v is not None})
    table.sort(key=lambda r: (r.get("overall_rank_score") is None, r.get("overall_rank_score") or 0))
    errors = {k: v["_error"] for k, v in next(iter(per.values())).items() if isinstance(v, dict) and "_error" in v}
    out = {"period": plabel, **({"project": project} if project else {}), **({"trade": trade} if trade else {}),
           "ranking": table, "measures": rows,
           "how_ranked": "Each measure ranks the vendors that have data for it (1 = best; all measures are "
                         "'lower is better'); overall_rank_score is the average rank (lower = better). Vendors "
                         "with few measures are ranked on less evidence: see measures_ranked.",
           "not_linkable": NOT_LINKABLE}
    if errors:
        out["sources_not_read"] = errors
    if unresolved:
        out["unresolved"] = unresolved
    return out


TOOLS = [
    {"name": "vendor_scorecard", "who": may_use,
     "description": "Scorecard of ONE vendor or contractor from the portal's records: registration, work orders "
                    "(count, WO numbers, open / overdue steps, check-step returns), bills (count, BWMS value, "
                    "stage now, average days token -> complete, stuck bills), gate deliveries with QC "
                    "rejections, linked POs, QSH observations. Fuzzy name match; replies ambiguous=true with "
                    "candidates when several match (then ask the user). Use for 'how is ABC Infra doing', "
                    "'bills stuck for XYZ', 'scorecard of contractor ...'.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Vendor / contractor name as the user said it"},
         "project": {"type": "string", "description": "Optional project filter (e.g. Curve, Sangam)"},
         "period": {"type": "string", "description": "this_fy (default), all, last_90_days, last_6_months, ..."}},
         "required": ["name"], "additionalProperties": False}},
    {"name": "vendor_compare", "who": may_use,
     "description": "Rank 2-6 vendors / contractors on the same measures (bill turnaround, stuck bills, overdue "
                    "WO steps, WO check returns, gate QC rejection %, open QSH observations). Give names, or a "
                    "trade / material to pick the most active vendors for it.",
     "input_schema": {"type": "object", "properties": {
         "names": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_COMPARE},
         "trade": {"type": "string", "description": "e.g. shuttering, plumbing, cement, steel"},
         "project": {"type": "string"}, "period": {"type": "string"}},
         "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if not may_use(scope):                     # never offered, but never trusted either
        raise tasks.ScopeError("Vendor scorecards need full access (the portal shows a vendor's records "
                               "across projects only to the All Access Admins).")
    if name == "vendor_scorecard":
        out = scorecard(scope, args.get("name"), args.get("project", ""), args.get("period", ""))
        return out
    if name == "vendor_compare":
        out = compare(scope, args.get("names"), args.get("trade", ""), args.get("project", ""),
                      args.get("period", ""))
        if out.get("ranking"):
            cols = []
            for r in out["ranking"]:
                cols += [k for k in r if k not in cols]
            state["last_table"] = {"title": "Vendor comparison", "columns": cols,
                                   "rows": [[r.get(c) for c in cols] for r in out["ranking"]]}
        return out
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
