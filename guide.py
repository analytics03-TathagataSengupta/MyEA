"""
The bot as a guide to the Together We Can portal (togetherwecan.alcoverealty.in):

  * portal_guide(topic)      how-to sections of knowledge/together_we_can_guide.md
                             (what a module is, menu path, steps, fields, rules);
  * fms_catalog(query)       the FMS that exist (published FMS Engine definitions);
  * fms_flow(fms_key)        one FMS's flow, read live from its definition: every
                             step in order, who does it, time allowed, decisions
                             and where each one leads, how-to text, raise form;
  * signed_flowchart(...)    the signed flowchart PDF(s) the PC uploaded on the
                             portal (alcovedb_2024.fms_signed_copy, S3
                             uploads/fms_signed/), sent on WhatsApp.

All reads; nothing here writes. Definitions are public process documents
inside the company, so every active employee may read any FMS's flow.
"""

import re
from pathlib import Path

import tasks

GUIDE = Path(__file__).resolve().parent / "knowledge" / "together_we_can_guide.md"
_KEY = re.compile(r"^[A-Za-z0-9_]{1,80}$")
_sections = None


# ── portal how-to ───────────────────────────────────────────────────────────
def _load():
    global _sections
    if _sections is None:
        text = GUIDE.read_text(encoding="utf-8") if GUIDE.exists() else ""
        parts, cur = [], {"title": "Overview", "path": [], "body": []}
        stack = []
        for line in text.splitlines():
            m = re.match(r"^(#{1,3})\s+(.*)", line)
            if m:
                if cur["body"]:
                    parts.append(cur)
                level, title = len(m.group(1)), m.group(2).strip()
                stack = [(lv, t) for lv, t in stack if lv < level]
                stack.append((level, title))
                cur = {"title": title, "path": [t for _, t in stack], "body": [line]}
            else:
                cur["body"].append(line)
        if cur["body"]:
            parts.append(cur)
        _sections = [dict(p, text="\n".join(p["body"]).strip()) for p in parts]
    return _sections


_STOP = {"how", "to", "do", "i", "a", "the", "in", "of", "what", "is", "kaise", "kare", "karo", "kivabe",
         "korbo", "kya", "hai", "ki", "ka", "ke", "on", "for", "and", "my", "can", "an", "it", "be"}


def portal_guide(topic, max_chars=7000):
    secs = _load()
    if not secs:
        return {"error": "The portal guide is not installed on this bot."}
    words = [w for w in re.findall(r"[a-z0-9]+", (topic or "").lower()) if w not in _STOP and len(w) > 1]
    if not words:
        return {"topics": sorted({s["path"][0] if s["path"] else s["title"] for s in secs})}

    def score(s):
        head = " ".join(s["path"]).lower()
        body = s["text"].lower()
        return sum(5 * head.count(w) + min(body.count(w), 5) for w in words)

    ranked = sorted(((score(s), i, s) for i, s in enumerate(secs)), key=lambda x: (-x[0], x[1]))
    out, used = [], 0
    for sc, _, s in ranked:
        if sc <= 0 or used + len(s["text"]) > max_chars:
            continue
        out.append({"section": " › ".join(s["path"]) or s["title"], "text": s["text"]})
        used += len(s["text"])
        if len(out) >= 6:
            break
    if not out:
        return {"found": False, "topics": sorted({s["path"][0] if s["path"] else s["title"] for s in secs})}
    return {"found": True, "sections": out,
            "note": "Answer from these sections only; if they do not cover it, say so and point to the menu."}


# ── FMS catalogue and flow (FMS Engine definitions) ─────────────────────────
def fms_catalog(query=""):
    q = re.sub(r"[^A-Za-z0-9 &/-]", "", query or "").strip().upper()
    where = "is_view = 1 AND status = 'published'"
    rows = tasks._q(f"SELECT fms_key, title, menu_group, task_db FROM alcovedb_2024.fms_definition "
                    f"WHERE {where} ORDER BY menu_group, title", limit=400)
    signed = {r["fms_key"] for r in tasks._q(
        "SELECT DISTINCT fms_key FROM alcovedb_2024.fms_signed_copy WHERE is_current = 1", limit=400)}
    out = []
    for r in rows:
        hay = f"{r['title']} {r.get('menu_group') or ''} {r['fms_key']}".upper().replace("_", " ")
        if q and not all(w in hay for w in q.split()):
            continue
        out.append({"fms_key": r["fms_key"], "title": r["title"], "menu": r.get("menu_group"),
                    "signed_flowchart": r["fms_key"] in signed})
    return out


def _lit(s):
    return "'" + str(s).replace("\\", "").replace("'", "") + "'"


def _names(codes):
    codes = sorted({c for c in codes if re.fullmatch(r"AR\d{6}", c or "")})
    if not codes:
        return {}
    rows = tasks._q("SELECT Emp_Code, Person_Accountable AS n FROM alcovedb_2024.Employee_Master "
                    f"WHERE Emp_Code IN ({tasks._in_list(codes)})", limit=500)
    return {r["Emp_Code"].strip().upper(): (r.get("n") or "").strip() for r in rows}


def _codes(*vals):
    out = []
    for v in vals:
        out += [c.strip().upper() for c in re.split(r"[,;\s]+", str(v or "")) if c.strip()]
    return out


def _tat(v, unit):
    if v in (None, "", 0, "0"):
        return ""
    unit = (unit or "h").lower()
    word = {"h": "hour", "hr": "hour", "hours": "hour", "d": "day", "days": "day", "wd": "working day",
            "m": "minute", "min": "minute"}.get(unit, unit)
    try:
        n = float(v)
        n = int(n) if n.is_integer() else n
    except (TypeError, ValueError):
        n = v
    return f"{n} {word}{'' if n == 1 or word.endswith('s') else 's'}"


def fms_flow(fms_key):
    key = (fms_key or "").strip()
    if not _KEY.match(key):
        hits = fms_catalog(fms_key)
        if len(hits) == 1:
            key = hits[0]["fms_key"]
        else:
            raise tasks.ScopeError("Which FMS? " + "; ".join(f"{h['title']} ({h['fms_key']})" for h in hits[:15])
                                   if hits else "No FMS by that name.")
    d = tasks._q("SELECT fms_id, fms_key, title, menu_group, current_version, raise_form_id, raise_open "
                 f"FROM alcovedb_2024.fms_definition WHERE fms_key = {_lit(key)} AND is_view = 1", limit=1)
    if not d:
        hits = fms_catalog(key.replace("_", " "))
        raise tasks.ScopeError("No FMS with that key." + (" Did you mean: " + "; ".join(
            f"{h['title']} ({h['fms_key']})" for h in hits[:10]) if hits else ""))
    d = d[0]
    fid, ver = int(d["fms_id"]), int(d.get("current_version") or 1)
    base = f"fms_id = {fid} AND version = {ver} AND COALESCE(is_view, 1) = 1"
    steps = tasks._q(f"SELECT step_code, sort, type, title, how_text, tat_value, tat_unit, doer_rule, doer_ref, "
                     f"primary_emp_code, secondary_emp_codes, approver_emp_code, form_id, link_fms_key "
                     f"FROM alcovedb_2024.fms_step WHERE {base} ORDER BY sort, step_code", limit=200)
    edges = tasks._q(f"SELECT from_step, to_step, branch, tat_value, tat_unit FROM alcovedb_2024.fms_edge "
                     f"WHERE {base} ORDER BY from_step, priority", limit=500)
    decs = tasks._q(f"SELECT step_code, label, to_step, needs_remark, needs_attachment FROM "
                    f"alcovedb_2024.fms_step_decision WHERE {base} ORDER BY step_code, sort", limit=500)
    pdoers = tasks._q(f"SELECT step_code, project_name, primary_emp_code, secondary_emp_codes FROM "
                      f"alcovedb_2024.fms_step_project_doer WHERE {base}", limit=500)
    form_ids = {int(s["form_id"]) for s in steps if s.get("form_id")}
    if d.get("raise_form_id"):
        form_ids.add(int(d["raise_form_id"]))
    fields = tasks._q(f"SELECT form_id, label, type, required, options FROM alcovedb_2024.fms_form_field "
                      f"WHERE form_id IN ({','.join(map(str, sorted(form_ids)))}) AND COALESCE(is_view, 1) = 1 "
                      f"ORDER BY form_id, sort", limit=1000) if form_ids else []
    names = _names(_codes(*[s.get(k) for s in steps for k in ("primary_emp_code", "secondary_emp_codes",
                                                              "approver_emp_code")],
                          *[p.get(k) for p in pdoers for k in ("primary_emp_code", "secondary_emp_codes")]))
    nm = lambda codes: ", ".join(names.get(c, c) for c in codes)  # noqa: E731
    title_of = {s["step_code"]: s.get("title") or s["step_code"] for s in steps}

    def form(fid_):
        return [f"{f['label']}{' *' if int(f.get('required') or 0) else ''} ({f.get('type')})"
                for f in fields if int(f["form_id"]) == fid_]

    out_steps = []
    for s in steps:
        code = s["step_code"]
        doer = nm(_codes(s.get("primary_emp_code")))
        backup = nm(_codes(s.get("secondary_emp_codes")))
        per_proj = [f"{p['project_name']}: {nm(_codes(p.get('primary_emp_code')))}"
                    for p in pdoers if p["step_code"] == code and p.get("primary_emp_code")]
        rule = (s.get("doer_rule") or "").strip()
        st = {"step": code, "title": s.get("title"), "type": s.get("type")}
        if doer or per_proj or rule:
            st["doer"] = doer or (f"by project: {'; '.join(per_proj)}" if per_proj else
                                  f"{rule}{(': ' + str(s['doer_ref'])) if s.get('doer_ref') else ''}")
            if per_proj and doer:
                st["doer_by_project"] = per_proj
        if backup:
            st["also"] = backup
        if s.get("approver_emp_code"):
            st["approver"] = nm(_codes(s["approver_emp_code"]))
        t = _tat(s.get("tat_value"), s.get("tat_unit"))
        if t:
            st["time_allowed"] = t
        if s.get("how_text"):
            st["how"] = str(s["how_text"]).strip()[:600]
        ds = [x for x in decs if x["step_code"] == code]
        if ds:
            st["decisions"] = [(f"{x['label']} → {x['to_step']} {title_of.get(x['to_step'], '')}".strip()
                                if x.get("to_step") else f"{x['label']} → ends the task")
                               + (" (remark needed)" if int(x.get("needs_remark") or 0) else "")
                               + (" (attachment needed)" if int(x.get("needs_attachment") or 0) else "")
                               for x in ds]
        else:
            nxt = [e for e in edges if e["from_step"] == code]
            if nxt:
                st["next"] = [(f"{e['branch']}: " if e.get("branch") else "") +
                              f"{e['to_step']} {title_of.get(e['to_step'], '')}".strip() for e in nxt]
        if s.get("form_id"):
            st["form"] = form(int(s["form_id"]))
        if s.get("link_fms_key"):
            st["starts_fms"] = s["link_fms_key"]
        out_steps.append(st)
    signed = tasks._q("SELECT id, part, label FROM alcovedb_2024.fms_signed_copy WHERE is_current = 1 "
                      f"AND fms_key = {_lit(d['fms_key'])} ORDER BY id", limit=20)
    return {"fms_key": d["fms_key"], "title": d["title"], "menu": d.get("menu_group"),
            "raise_form": form(int(d["raise_form_id"])) if d.get("raise_form_id") else [],
            "who_can_raise": "anyone" if int(d.get("raise_open") or 0) else "the FMS's raisers / first doer",
            "steps": out_steps,
            "signed_flowcharts": [{"part": r.get("part") or "", "label": r.get("label")} for r in signed],
            "notes": ["* = required field.",
                      "Times are working time (office hours, Sundays and holidays skipped) unless stated."]}


def signed_flowchart(fms_key, part=""):
    """[(bytes, file_name, mime)] of the FMS's current signed flowchart(s)."""
    import attachments
    key = (fms_key or "").strip()
    if not _KEY.match(key):
        raise tasks.ScopeError("Give the FMS key (from fms_catalog).")
    rows = tasks._q("SELECT part, label, s3_path FROM alcovedb_2024.fms_signed_copy WHERE is_current = 1 "
                    f"AND fms_key = {_lit(key)} ORDER BY id", limit=20)
    if part:
        rows = [r for r in rows if (r.get("part") or "") == part] or rows
    if not rows:
        raise tasks.ScopeError("No signed flowchart has been uploaded for this FMS yet.")
    out = []
    for r in rows[:5]:
        data, _name, mime = attachments.fetch("intrasite", r["s3_path"])
        label = re.sub(r"[^A-Za-z0-9 ._-]+", "", r.get("label") or key).strip() or key
        out.append((data, f"Signed flowchart - {label}.pdf", mime or "application/pdf"))
    return out
