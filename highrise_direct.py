"""
HighRise ERP (Microsoft SQL Server 2017) -- direct read-only connection.

Owner, 22-Dec-2026: the bot connects to HighRise itself (HIGHRISE_HOST /
HIGHRISE_PORT / HIGHRISE_USER / HIGHRISE_PASSWORD in .env) instead of only
through the MCP server's highrise_* tools. When HIGHRISE_HOST is empty the
bot keeps using MCP (call() below falls back).

query() accepts one SELECT / WITH statement, refuses write and admin
keywords, runs under READ UNCOMMITTED (never blocks the ERP) and always
rolls back. (22-Dec-2026 the login was SELECT-only; on 27-Dec-2026 it was
found to be sysadmin, so these code checks are now the only guard: keep them.)

The first write (owner, 27-Dec-2026: "allow to do work from WhatsApp ... in live
all modules"): token_process() runs HighRise's own workflow procedure
H2KAdmin.dbo.SP_WEB_Token_Process -- the call the web app makes when someone
approves / sends back / closes an item in their workflow inbox -- with a fixed
statement and typed parameters. It is called only from a YES-confirmed
features/highrise_workflow action. The second write, create_indent(), runs
HighRise's own indent save procedure (Sp_RequisitionHeader_InsertUpdate) the
same way, and approve_indent() HighRise's Requisition Approve procedure
(Sp_RequisitionApprove), both only from YES-confirmed features/highrise_indent
actions. Nothing else here writes.

The three entry points answer like the MCP tools they replace:
  search_objects(pattern)            -> {"matches": [{"database", "table", "column"}...]}
  describe_table(database, table)    -> {"database", "table", "columns": [{"name", "type", "nullable"}...]}
  query(sql, database, limit)        -> {"columns": [...], "rows": [[...]...], "row_count", "truncated"}
"""

import datetime as _dt
import decimal
import re
import threading
import time
import uuid

import config

SYSTEM_DBS = {"master", "model", "msdb", "tempdb"}
LOGIN_TIMEOUT, QUERY_TIMEOUT = 15, 90
MAX_ROWS = 2000

_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|exec|execute|sp_\w+|xp_\w+|grant|revoke|"
    r"deny|into|openrowset|openquery|opendatasource|bulk|shutdown|dbcc|backup|restore|kill|reconfigure|"
    r"waitfor|use|set|declare|begin|commit|rollback|save|go|readtext|writetext|updatetext)\b", re.I)


class HighRiseError(Exception):
    pass


def configured():
    return bool(config.HIGHRISE_HOST and config.HIGHRISE_USER and config.HIGHRISE_PASSWORD)


def _connect(database=None):
    import pymssql  # optional dependency: only needed when HIGHRISE_HOST is set
    try:
        # Public IP (not the VPN): TLS required. FreeTDS refuses to connect when the
        # server cannot encrypt; it does not verify the certificate.
        return pymssql.connect(server=config.HIGHRISE_HOST, port=str(config.HIGHRISE_PORT or 1433),
                               tds_version="7.4", encryption="require",
                               user=config.HIGHRISE_USER, password=config.HIGHRISE_PASSWORD,
                               database=database or "master", login_timeout=LOGIN_TIMEOUT,
                               timeout=QUERY_TIMEOUT, appname="alcove-executive-assistant", charset="UTF-8")
    except Exception as exc:  # noqa: BLE001 - never echo the login back
        raise HighRiseError(f"The HighRise SQL Server ({config.HIGHRISE_HOST}) is not reachable just now: "
                            f"{type(exc).__name__}") from None


_DBS = {"at": 0.0, "names": []}
_DBS_LOCK = threading.Lock()


def databases():
    """User databases the login can open (cached 10 minutes). Some names carry
    a trailing space ('Accounts '), kept as they are."""
    with _DBS_LOCK:
        if time.time() - _DBS["at"] < 600 and _DBS["names"]:
            return list(_DBS["names"])
    c = _connect()
    try:
        cur = c.cursor()
        cur.execute("SELECT name FROM sys.databases WHERE HAS_DBACCESS(name) = 1 AND state = 0 ORDER BY name")
        names = [r[0] for r in cur.fetchall() if r[0].strip().lower() not in SYSTEM_DBS]
    finally:
        c.close()
    with _DBS_LOCK:
        _DBS.update(at=time.time(), names=names)
    return list(names)


def _db(name):
    want = str(name or "").strip().lower()
    for d in databases():
        if d.strip().lower() == want:
            return d
    raise HighRiseError(f"No HighRise database “{name}”. Databases: {', '.join(d.strip() for d in databases())}")


def _strip(sql):
    """SQL with comments and string / bracketed-identifier contents blanked, for the keyword check."""
    s = re.sub(r"--[^\n]*", " ", sql)
    s = re.sub(r"/\*.*?\*/", " ", s, flags=re.S)
    s = re.sub(r"N?'(?:[^']|'')*'", "''", s)
    s = re.sub(r"\[[^\]]*\]", "[x]", s)
    s = re.sub(r'"[^"]*"', '"x"', s)
    return s


def check_select(sql):
    s = _strip(sql).strip().rstrip(";").strip()
    if not s:
        raise HighRiseError("Empty query.")
    if ";" in s:
        raise HighRiseError("One statement only.")
    if not re.match(r"(?is)^(select|with)\b", s):
        raise HighRiseError("Only SELECT (or WITH ... SELECT) is allowed on HighRise.")
    m = _FORBIDDEN.search(s)
    if m:
        raise HighRiseError(f"“{m.group(1).upper()}” is not allowed: HighRise is read-only for the bot.")
    return sql.strip().rstrip(";")


def _val(v):
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() and abs(v) < 2 ** 53 else float(v)
    if isinstance(v, (_dt.datetime, _dt.date, _dt.time)):
        return v.isoformat(sep=" ") if isinstance(v, _dt.datetime) else v.isoformat()
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        return f"<{len(v)} bytes>"
    return v


def query(sql, database, limit=200):
    sql = check_select(sql)
    limit = max(1, min(int(limit or 200), MAX_ROWS))
    c = _connect(_db(database))
    try:
        c.autocommit(False)
        cur = c.cursor()
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED")
        try:
            cur.execute(sql)
        except Exception as exc:  # noqa: BLE001 - SQL Server's own message, no login in it
            raise HighRiseError(f"HighRise query failed: {str(exc)[:500]}") from None
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchmany(limit + 1)
        c.rollback()
    finally:
        c.close()
    truncated = len(rows) > limit
    rows = [[_val(v) for v in r] for r in rows[:limit]]
    return {"database": database, "columns": cols, "rows": rows, "row_count": len(rows), "truncated": truncated}


def rows(sql, database, limit=200):
    out = query(sql, database, limit)
    return [dict(zip(out["columns"], r)) for r in out["rows"]]


def search_objects(pattern, database=None, max_matches=300):
    pat = str(pattern or "").strip()
    if not pat or len(pat) > 100:
        raise HighRiseError("Give a word to look for (up to 100 characters).")
    like = "%" + pat.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]") + "%"
    out = []
    for d in ([_db(database)] if str(database or "").strip() else databases()):
        if len(out) >= max_matches:
            break
        try:
            c = _connect(d)
        except HighRiseError:
            continue
        try:
            cur = c.cursor()
            cur.execute("""SELECT TOP 200 TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
                            WHERE TABLE_NAME LIKE %s OR COLUMN_NAME LIKE %s
                            ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION""", (like, like))
            for sch, tab, col in cur.fetchall():
                out.append({"database": d, "table": f"{sch}.{tab}", "column": col})
        except Exception:  # noqa: BLE001 - one unreadable database does not stop the search
            pass
        finally:
            c.close()
    return {"pattern": pat, "matches": out[:max_matches], "truncated": len(out) > max_matches}


def describe_table(database, table):
    db = _db(database)
    parts = [p.strip("[] ") for p in str(table or "").split(".") if p.strip()]
    if not parts or len(parts) > 2:
        raise HighRiseError("Give the table as schema.table (e.g. dbo.ItemMaster).")
    sch, tab = (parts if len(parts) == 2 else ["dbo", parts[0]])
    c = _connect(db)
    try:
        cur = c.cursor()
        cur.execute("""SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE
                         FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
                        ORDER BY ORDINAL_POSITION""", (sch, tab))
        cols = [{"name": n, "type": t + (f"({ln})" if ln and ln > 0 else ""), "nullable": nl == "YES"}
                for n, t, ln, nl in cur.fetchall()]
    finally:
        c.close()
    if not cols:
        raise HighRiseError(f"No table {sch}.{tab} in {db.strip()}.")
    return {"database": db, "table": f"{sch}.{tab}", "columns": cols}


_TOKEN_PROCESS = ("EXEC H2KAdmin.dbo.SP_WEB_Token_Process @TransactionId = %d, @Remark = %s, @Status = %d, "
                  "@Processed_By = %s, @ToCategoryId = %d, @ToUserId = %d, @GUID = %d")
TOKEN_APPROVE, TOKEN_SEND_BACK, TOKEN_CLOSE = 1, 2, 4


def token_process(transaction_id, status, processed_by, remark, to_cat=0, to_user=0, guid=504):
    """Approve (1) / send back (2) / close (4) one workflow item, exactly as the
    HighRise web inbox does. The procedure checks the item's state and runs in
    its own transaction (rolls back on any error); its error text is returned
    as HighRiseError. Fixed statement, typed parameters: no SQL is built here."""
    if int(status) not in (TOKEN_APPROVE, TOKEN_SEND_BACK, TOKEN_CLOSE):
        raise HighRiseError("Unknown workflow action.")
    params = (int(transaction_id), str(remark or "")[:1000], int(status), str(processed_by or "").strip()[:255],
              int(to_cat or 0), int(to_user or 0), int(guid))
    if not params[3]:
        raise HighRiseError("No HighRise user to act as.")
    c = _connect("H2KAdmin")
    try:
        c.autocommit(True)          # the procedure opens and commits / rolls back its own transaction
        cur = c.cursor()
        try:
            cur.execute(_TOKEN_PROCESS, params)
            while cur.nextset():    # drain any result sets so errors raised later still surface
                pass
        except Exception as exc:  # noqa: BLE001 - SQL Server's own message, no login in it
            raise _refused(exc) from None
    finally:
        c.close()


def _refused(exc):
    msg = re.sub(r"\s+", " ", str(exc))
    m = re.search(r"b'([^']{3,300})", msg) or re.search(r"\(\d+, b?\"?([^\"]{3,300})", msg)
    return HighRiseError("HighRise refused: " + (m.group(1).split("DB-Lib")[0].strip() if m else msg[:300]))


# The second write (owner, 27-Dec-2026, "do it": create indents from WhatsApp): one Material Requisition
# line through HighRise's own save procedure -- the one the web Material Requisition screen runs per line
# (Sp_Web_RequisitionHeader_InsertUpdate loops over it). It checks project status / start date, task
# lock / status / project, zero estimated rate and the estimate quantity lock, numbers the indent, writes
# the audit trail and sends HighRise's alerts. Status 1 = Unapproved, type 1 = Material Wise Requisition.
_CREATE_INDENT = ("SET NOCOUNT ON; DECLARE @id int = 0, @sr int = 0; "
                  "EXEC HighrisePurchase.dbo.Sp_RequisitionHeader_InsertUpdate @ReqH_id = @id OUTPUT, "
                  "@ReqSr_no = @sr OUTPUT, @Project_Id = %d, @TaskNo = %d, @Material_Id = %d, "
                  "@Requisition_Date = %s, @Requirement_Date = %s, @Qty = %s, @Specifications = %s, "
                  "@Remark = %s, @Priority_Id = %d, @Brand = 0, @ReqStatus_Id = 1, @Requisition_Type = 1, "
                  "@user_name = %s, @host_name = %s, @Parent_Budget_Id = 0; "
                  "SELECT @id AS ReqH_id, @sr AS ReqSr_no;")


def create_indent(project_id, task_no, material_id, qty, required_date, user_name, specification="",
                  remark="", priority=3, host="WhatsApp"):
    """Create one indent line; returns (ReqH_id, ReqSr_no). Fixed statement, typed parameters."""
    q = decimal.Decimal(str(qty)).quantize(decimal.Decimal("0.0001"))
    if q <= 0 or q >= decimal.Decimal("100000000"):
        raise HighRiseError("Quantity must be more than 0.")
    if int(priority) not in (1, 2, 3, 4):
        raise HighRiseError("Priority must be 1-4.")
    user = str(user_name or "").strip()[:30]
    if not user:
        raise HighRiseError("No HighRise user to act as.")
    today = _dt.datetime.combine(_dt.date.today(), _dt.time(12))
    need = _dt.datetime.combine(required_date, _dt.time(12))
    params = (int(project_id), int(task_no), int(material_id), today, need, q,
              str(specification or "")[:4000], str(remark or "")[:4000], int(priority), user, str(host)[:30])
    out = _run_out("HighrisePurchase", _CREATE_INDENT, params, "ReqH_id")
    if not out or not int(out.get("ReqH_id") or 0):
        raise HighRiseError("HighRise did not create the indent (no number returned).")
    return int(out["ReqH_id"]), int(out["ReqSr_no"] or 0)


# The third write (owner, 27-Dec-2026, "do": approvals outside the workflow inbox): Requisition Approve, as
# the web RequisitionApprove.aspx -- approves a quantity of an indent, adds the approved line (Requisition),
# updates the indent's approved total / status and opens its Req_App workflow item (process 160). The
# procedure checks approved <= indent qty and <= the task estimate; its own transaction.
_APPROVE_INDENT = ("SET NOCOUNT ON; DECLARE @d datetime = GETDATE(), @det int = 0, @tok int = 0; "
                   "EXEC HighrisePurchase.dbo.Sp_RequisitionApprove @Requistion_Id = %d, @Approval_Date = @d, "
                   "@Approved_Qty = %s, @Approved_by = %s, @ReqStatus_Id = 1, @ReqDet_id = @det OUTPUT, "
                   "@Token_id = @tok OUTPUT, @Requisition_type = %d, @User_name = %s, @Host_Name = %s, "
                   "@Map_Id = 0, @Remark = %s; "
                   "SELECT @det AS ReqDet_id, @tok AS Token_id;")


def _run_out(database, statement, params, key):
    """Run one fixed statement (autocommit: the procedure owns its transaction); the row holding `key`."""
    c = _connect(database)
    out = None
    try:
        c.autocommit(True)
        cur = c.cursor(as_dict=True)
        try:
            cur.execute(statement, params)
            while True:
                if cur.description:
                    for r in cur.fetchall():
                        if key in r:
                            out = r
                if not cur.nextset():
                    break
        except Exception as exc:  # noqa: BLE001
            raise _refused(exc) from None
    finally:
        c.close()
    return out


def approve_indent(reqh_id, qty, user_name, remark="", requisition_type=1, host="WhatsApp"):
    """Approve qty of one indent; returns (approved line id, workflow token id)."""
    q = decimal.Decimal(str(qty)).quantize(decimal.Decimal("0.0001"))
    if q <= 0:
        raise HighRiseError("Quantity must be more than 0.")
    user = str(user_name or "").strip()[:50]
    if not user:
        raise HighRiseError("No HighRise user to act as.")
    if int(requisition_type) == 2:
        raise HighRiseError("This kind of requisition is not approved here.")
    out = _run_out("HighrisePurchase", _APPROVE_INDENT,
                   (int(reqh_id), q, user, int(requisition_type), user, str(host)[:50], str(remark or "")[:4000]),
                   "ReqDet_id")
    if not out or not int(out.get("ReqDet_id") or 0):
        raise HighRiseError("HighRise did not approve the indent.")
    return int(out["ReqDet_id"]), int(out.get("Token_id") or 0)


def call(name, args):
    """The highrise_* tools: direct when configured, else through the MCP server."""
    if not configured():
        import mcp_client
        if name == "highrise_search_objects":   # the MCP tool takes the pattern only
            args = {"pattern": args.get("pattern") or ""}
        return mcp_client.call_tool(name, args)
    if name == "highrise_query":
        return query(args.get("sql") or "", args.get("database") or "", args.get("limit") or 200)
    if name == "highrise_describe_table":
        return describe_table(args.get("database") or "", args.get("table") or "")
    if name == "highrise_search_objects":
        return search_objects(args.get("pattern") or "", args.get("database"))
    raise HighRiseError(f"unknown HighRise tool {name}")
