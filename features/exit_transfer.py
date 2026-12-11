"""
Exit transfer: hand ALL of a leaver's open work to another employee, across
every database -- the portal's own CLI, New Intrasite V2/transfer_employee_tasks.py
(vendored UNCHANGED as vendor/intrasite/transfer_employee_tasks.py).

The script's preview / apply live inside its main() (argparse + print), so they
cannot be called as functions. Everything else is imported from the vendored
copy -- the table discovery (table_columns), the name lookup (employee_name),
the quoting (q) and every rule constant (CODE_COLS, OPEN_STATUSES, TEXT_TYPES,
SKIP_TABLE_WORDS, FROZEN_TABLES, HOD_LIVE_COLUMNS, ARCHIVE / SYSTEM schemas) --
and _plan() below repeats main()'s loop statement for statement
(transfer_employee_tasks.py:243-330), returning the lines instead of printing.

  preview  read-only: the bot's write login inside START TRANSACTION READ ONLY,
           always rolled back (so it sees exactly the tables apply will see);
           without a write login, tasks._q (direct MySQL read-only session).
  apply    one writes.tx() transaction, exactly the script's UPDATEs; any
           error rolls everything back. Then the receiver is told on WhatsApp.

Who: the full-access list only (owner's rule). Ending the leaver's login (the
script's default, = Revoke on /hr/employee_management) is additionally limited
to the portal's Revoke list TWC_ACCESS_ADMIN_IDS (APP.py:1334, check at
APP.py:38386), and never one's own login (APP.py:38845); everyone else on the
full-access list must use keep_active.
"""

import contextlib
import importlib.util
import logging
import re
from pathlib import Path

import access
import actions
import features
import tasks

log = logging.getLogger("features.exit_transfer")

NAME = "exit_transfer"
PROMPT = ("- Exit transfer (full access): to hand ALL of a leaver's open work to someone, call "
          "exit_transfer_preview first and show the counts, then prepare_exit_transfer. By default the "
          "leaver's login is ended too; keep_active=true moves the work but keeps their login.")

# APP.py:1334 TWC_ACCESS_ADMIN_IDS: who may Revoke a login (employee management).
TWC_ACCESS_ADMIN_IDS = {"AR000356", "AR001866", "AR002221", "AR002251", "AR002252", "AR000623", "AR000773"}

_PERSON = {"type": "string", "description": "Employee code (AR000123) or name."}
TOOLS = [
    {"name": "exit_transfer_preview", "who": "full",
     "description": "Read-only preview of handing ALL of one employee's open work (every FMS, delegation, "
                    "checklist, ticket ... in every database) to another: per-table counts of what would "
                    "move, what needs a person to review, and the login change. Nothing is written. "
                    "Slow (scans every database): say so first.",
     "input_schema": {"type": "object", "properties": {
         "from": _PERSON, "to": _PERSON,
         "keep_active": {"type": "boolean", "description": "true = the person is NOT leaving: move the "
                                                           "work but keep their login active."}},
         "required": ["from", "to"], "additionalProperties": False}},
    {"name": "prepare_exit_transfer", "who": "full",
     "description": "After exit_transfer_preview: propose the transfer (and, unless keep_active, ending the "
                    "leaver's login). The asker must reply YES; then it is applied in one transaction and "
                    "the receiver is told on WhatsApp.",
     "input_schema": {"type": "object", "properties": {
         "from": _PERSON, "to": _PERSON, "keep_active": {"type": "boolean"}},
         "required": ["from", "to"], "additionalProperties": False}},
]

_VENDOR = Path(__file__).resolve().parent.parent / "vendor" / "intrasite" / "transfer_employee_tasks.py"
_T = None


def script():
    """The vendored transfer_employee_tasks module (imported by path, so it
    neither needs nor changes sys.path; importing it has no side effects)."""
    global _T
    if _T is None:
        spec = importlib.util.spec_from_file_location("transfer_employee_tasks", _VENDOR)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _T = mod
    return _T


# ── the script's main() loop, returning instead of printing ─────────────────
def _plan(cur, src, dst, apply, keep_active):
    """transfer_employee_tasks.py:243-330, line for line. With apply=False
    only SELECTs run. Returns {"changed": [...], "review": [...], "items":
    [(label, rows, kind)], "login": str|None}."""
    T = script()
    q = T.q
    changed, review, items = [], [], []
    for (schema, table), cols in sorted(T.table_columns(cur).items()):
        codes = [c for c in T.CODE_COLS if c in cols and cols[c][1] in T.TEXT_TYPES]
        derived = T.HOD_LIVE_COLUMNS.get((schema.lower(), table.lower()))
        if derived:
            codes = [c for c in codes if c != derived[0].lower()]
        if not codes:
            continue
        tname = f"{schema}.{table}"
        skip = (any(w in table.lower() for w in T.SKIP_TABLE_WORDS)
                or (schema.lower(), table.lower()) in T.FROZEN_TABLES)
        status = cols.get("status", (None,))[0]

        where_open = []
        if status:
            where_open.append(f"LOWER(TRIM({q(status)})) IN ({','.join(['%s'] * len(T.OPEN_STATUSES))})")
        if "current_stage" in cols:
            where_open.append(f"COALESCE({q(cols['current_stage'][0])}, '') <> 'Completed'")
        if "is_view" in cols:
            where_open.append(f"{q(cols['is_view'][0])} = 1")
        open_sql = " AND ".join(where_open) or "1=1"
        open_args = list(T.OPEN_STATUSES) if status else []

        for code in codes:
            col = q(cols[code][0])
            base = f"FROM {q(schema)}.{q(table)} WHERE {open_sql} AND "
            exact = f"UPPER(TRIM({col})) = %s"
            pool = (f"{col} LIKE '%%,%%' AND "
                    f"FIND_IN_SET(%s, UPPER(REPLACE({col}, ' ', ''))) > 0")
            other = (f"UPPER({col}) LIKE %s AND UPPER(TRIM({col})) <> %s AND NOT "
                     f"({col} LIKE '%%,%%' AND FIND_IN_SET(%s, UPPER(REPLACE({col}, ' ', ''))) > 0)")

            def count(cond, args):
                cur.execute(f"SELECT COUNT(*) n {base}{cond}", open_args + args)
                return int((cur.fetchone() or {}).get("n") or 0)

            n_exact = count(exact, [src])
            n_pool = count(pool, [src])
            n_other = count(other, [f"%{src}%", src, src])
            if not (n_exact or n_pool or n_other):
                continue
            label = f"{tname}.{cols[code][0]}"
            if skip or not status:
                why = ("frozen table (no longer live work)" if (schema.lower(), table.lower()) in T.FROZEN_TABLES
                       else "log/history table" if skip else "no status column (master/config)")
                review.append(f"{label}: {n_exact + n_pool + n_other} row(s) - {why}")
                continue
            if n_other:
                review.append(f"{label}: {n_other} open row(s) in an unrecognised format")
            if n_exact:
                if apply:
                    cur.execute(f"UPDATE {q(schema)}.{q(table)} SET {col} = %s "
                                f"WHERE {open_sql} AND {exact}", [dst] + open_args + [src])
                changed.append(f"{label}: {n_exact} open task(s) reassigned")
                items.append((label, n_exact, "reassigned"))
            if n_pool:
                swapped = (f"TRIM(BOTH ',' FROM REPLACE(CONCAT(',', UPPER(REPLACE({col}, ' ', '')), ','), "
                           f"CONCAT(',', %s, ','), CONCAT(',', %s, ',')))")
                dropped = (f"TRIM(BOTH ',' FROM REPLACE(CONCAT(',', UPPER(REPLACE({col}, ' ', '')), ','), "
                           f"CONCAT(',', %s, ','), ','))")
                if apply:
                    cur.execute(f"""UPDATE {q(schema)}.{q(table)}
                                       SET {col} = IF(FIND_IN_SET(%s, UPPER(REPLACE({col}, ' ', ''))) > 0,
                                                      {dropped}, {swapped})
                                     WHERE {open_sql} AND {pool}""",
                                [dst, src, src, dst] + open_args + [src])
                changed.append(f"{label}: {n_pool} open task pool(s) updated")
                items.append((label, n_pool, "pool"))

    # Login: same effect as Revoke on /hr/employee_management (script :315-325).
    login = None
    cur.execute("""SELECT STATUS FROM alcovedb_2024.employee_master
                    WHERE UPPER(TRIM(Emp_Code)) = %s""", (src,))
    row = cur.fetchone()
    if not keep_active and row and (row["STATUS"] or "").strip().upper() != "INACTIVE":
        if apply:
            import secrets
            cur.execute("""UPDATE alcovedb_2024.employee_master SET STATUS = 'INACTIVE'
                            WHERE UPPER(TRIM(Emp_Code)) = %s""", (src,))
            cur.execute("""UPDATE alcovedb_2024.emp_active_sessions SET Session_Token = %s
                            WHERE UPPER(TRIM(Emp_Code)) = %s""",
                        ("revoked:" + secrets.token_urlsafe(12), src))
        login = f"alcovedb_2024.employee_master: STATUS {row['STATUS']!r} -> 'INACTIVE', session ended"
        changed.append(login)
    return {"changed": changed, "review": review, "items": items, "login": login}


# ── read-only cursors for the preview ───────────────────────────────────────
class _QCursor:
    """A DB-API-ish cursor over tasks._q (read-only session), for the preview
    when the bot has no write login. Parameters are escaped by pymysql."""

    def __init__(self):
        self._rows = []

    def execute(self, sql, params=None):
        if not re.match(r"\s*select\b", sql, re.I):
            raise RuntimeError("read-only cursor: SELECT only")
        if params is not None:
            from pymysql.converters import escape_item
            sql = sql % tuple(escape_item(p, "utf8mb4") for p in params)
        self._rows = tasks._q(sql, limit=500000)
        return len(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


@contextlib.contextmanager
def _ro_cursor():
    import writes
    if writes.enabled():
        conn = writes._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("START TRANSACTION READ ONLY")
                yield cur
        finally:
            try:
                conn.rollback()
            finally:
                conn.close()
    else:
        yield _QCursor()


def _preview(src, dst, keep_active):
    try:
        with _ro_cursor() as cur:
            return _plan(cur, src, dst, apply=False, keep_active=keep_active)
    except tasks.ScopeError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("exit transfer preview failed: %s", exc)
        raise tasks.ScopeError("The preview needs direct database access, which is not available here "
                               f"({str(exc)[:120]}). Try again on the server bot.")


# ── people ──────────────────────────────────────────────────────────────────
def _leaver(scope, who):
    """The person leaving: active (actions.find_one) or already INACTIVE
    (HR may have revoked the login first; the script accepts any code)."""
    try:
        e = actions.find_one(who, scope)
        return {"code": e["code"], "name": e["name"], "status": "ACTIVE"}
    except tasks.ScopeError as first:
        q = (who or "").strip()
        if tasks._CODE_RE.match(q.upper()):
            where = f"Emp_Code = '{tasks._code(q)}'"
        else:
            words = [w for w in re.sub(r"[^A-Za-z .]", " ", q).split() if w]
            if sum(len(w) for w in words) < 3:
                raise first
            where = "Person_Accountable LIKE '%" + "%".join(words) + "%'"
        rows = tasks._q("SELECT Emp_Code, Person_Accountable AS name, STATUS FROM alcovedb_2024.Employee_Master "
                        f"WHERE {where} ORDER BY Emp_Code", limit=10)
        rows = [r for r in rows if tasks._CODE_RE.match(str(r.get("Emp_Code") or "").strip().upper())]
        if not rows:
            raise first
        if len(rows) > 1:
            raise tasks.ScopeError("More than one person matches: " + ", ".join(
                f"{(r.get('name') or '').strip()} ({r['Emp_Code'].strip().upper()}, {r.get('STATUS') or '?'})"
                for r in rows[:8]) + ". Ask which one (code).")
        r = rows[0]
        return {"code": r["Emp_Code"].strip().upper(), "name": (r.get("name") or "").strip(),
                "status": (r.get("STATUS") or "").strip().upper()}


def _people(scope, args):
    src = _leaver(scope, args.get("from"))
    dst = actions.find_one(args.get("to"), scope)          # active employees only
    if src["code"] == dst["code"]:
        raise tasks.ScopeError("The leaver and the receiver are the same person.")
    return src, {"code": dst["code"], "name": dst["name"]}


def _login_check(actor, src_code, keep_active):
    if keep_active:
        return
    if actor not in TWC_ACCESS_ADMIN_IDS:
        raise tasks.ScopeError("Ending someone's login is limited to the portal's Revoke list "
                               "(Employee Management). Use keep_active=true to move only the work.")
    if actor == src_code:
        raise tasks.ScopeError("You cannot end your own login.")


def _view(res, src, dst, keep_active, limit=60):
    total = sum(n for _, n, _ in res["items"])
    return {"from": src, "to": dst, "keep_active": bool(keep_active),
            "open_rows_to_move": total, "tables": len({lbl for lbl, _, _ in res["items"]}),
            "will_change": res["changed"][:limit],
            **({"more_changes": len(res["changed"]) - limit} if len(res["changed"]) > limit else {}),
            "review_by_hand": res["review"][:30],
            **({"more_review": len(res["review"]) - 30} if len(res["review"]) > 30 else {}),
            "login": res["login"] or ("kept active" if keep_active else "already inactive"),
            "note": "Preview only, nothing written."}


def run(scope, phone, name, args, state):
    keep = bool(args.get("keep_active"))
    if name == "exit_transfer_preview":
        src, dst = _people(scope, args)
        return _view(_preview(src["code"], dst["code"], keep), src, dst, keep)
    if name == "prepare_exit_transfer":
        actor = scope.me["emp_code"]
        src, dst = _people(scope, args)
        _login_check(actor, src["code"], keep)
        res = _preview(src["code"], dst["code"], keep)
        total = sum(n for _, n, _ in res["items"])
        if not res["items"] and not res["login"]:
            raise tasks.ScopeError(f"{src['name']} ({src['code']}) has no open work to move"
                                   + ("." if keep else " and the login is already inactive."))
        lines = [f"Hand over all open work of *{src['name']}* ({src['code']}) to *{dst['name']}* ({dst['code']})",
                 f"• {total} open row(s) in {len({l for l, _, _ in res['items']})} table(s)"]
        lines += [f"  - {c}" for c in res["changed"][:12] if c != res["login"]]
        if len(res["changed"]) > 12:
            lines.append(f"  - … and {len(res['changed']) - 12} more")
        lines.append("• Login: " + ("kept active" if keep else
                                    "ended (STATUS INACTIVE, session closed)" if res["login"] else
                                    "already inactive"))
        if res["review"]:
            lines.append(f"• {len(res['review'])} item(s) are NOT changed and need a person to review")
        lines.append(f"• {dst['name']} will be told on WhatsApp")
        params = {"src": src["code"], "src_name": src["name"], "dst": dst["code"],
                  "dst_name": dst["name"], "keep_active": keep}
        return features.propose(phone, NAME, "apply", params, "\n".join(lines), actor)
    raise tasks.ScopeError("Unknown tool.")


def _apply(params, actor, phone):
    import writes
    src, dst, keep = params["src"], params["dst"], bool(params.get("keep_active"))
    digits = re.sub(r"\D", "", phone or "")
    if not access.is_full_access({actor}, digits):
        raise writes.WriteError("Only the full-access list may transfer someone's work.")
    _login_check(actor, src, keep)
    if src == dst:
        raise writes.WriteError("The leaver and the receiver are the same person.")
    with writes.tx() as cur:
        # Re-check inside the transaction: the receiver must still exist and be active.
        cur.execute("""SELECT STATUS FROM alcovedb_2024.employee_master
                        WHERE UPPER(TRIM(Emp_Code)) = %s LIMIT 1""", (dst,))
        row = cur.fetchone()
        if not row:
            raise writes.WriteError(f"{dst} is not in employee_master.")      # script :236
        if (row.get("STATUS") or "").strip().upper() == "INACTIVE":
            raise writes.WriteError(f"{params.get('dst_name') or dst} is no longer active.")
        res = _plan(cur, src, dst, apply=True, keep_active=keep)
    total = sum(n for _, n, _ in res["items"])
    tables = len({lbl for lbl, _, _ in res["items"]})
    by_db = {}
    for lbl, n, _ in res["items"]:
        by_db[lbl.split(".", 1)[0]] = by_db.get(lbl.split(".", 1)[0], 0) + n
    top = sorted(by_db.items(), key=lambda kv: -kv[1])[:6]
    if total:
        actions.notify(dst, "*Work handed over to you*\n"
                       f"{total} open task(s) of {params.get('src_name') or src} ({src}) are now yours"
                       + (": " + ", ".join(f"{db} {n}" for db, n in top) if top else "")
                       + ".\nPlease check your FMS / task lists on Together We Can.",
                       f"ea-exit-{src}-{dst}")
    msg = (f"Done: {total} open row(s) in {tables} table(s) moved from {params.get('src_name') or src} "
           f"to {params.get('dst_name') or dst}.")
    if res["login"]:
        msg += " Their login is ended."
    if res["review"]:
        msg += f" {len(res['review'])} item(s) were not changed and need a person to review: " + \
               "; ".join(res["review"][:5]) + (" …" if len(res["review"]) > 5 else "")
    if total:
        msg += f" {params.get('dst_name') or dst} has been told."
    return msg


ACTIONS = {"apply": _apply}
JOBS = []
