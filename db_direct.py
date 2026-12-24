"""
Direct, read-only MySQL access to the intrasite databases. It is the
alternative to alcove_mcp_server, and the faster path when this machine
can reach the database (office LAN or WireGuard VPN).

Read-only is enforced three times, because the configured login may have
more rights than this bot needs:
  1. Only statements starting with SELECT or WITH are sent; ';' is refused.
  2. Every connection opens with SESSION TRANSACTION READ ONLY, so MySQL
     itself rejects any write on it.
  3. A per-statement time limit (MAX_EXECUTION_TIME) protects the shared
     server from a runaway query; the EM calculation once blocked it.

The settings are MYSQL_HOST / MYSQL_PORT / MYSQL_USER / MYSQL_PASSWORD, plus
optional MYSQL_SSL_CA / MYSQL_SSL_CERT / MYSQL_SSL_KEY for the client
certificate the database server requires off-LAN.
"""

import os
import re
import ssl
import threading

import config

_local = threading.local()
_SELECT_RE = re.compile(r"^\s*(SELECT|WITH)\b", re.IGNORECASE)


class DirectDBError(Exception):
    pass


def configured():
    return bool(config.MYSQL_HOST and config.MYSQL_USER)


def _connect():
    import pymysql
    kwargs = dict(host=config.MYSQL_HOST, port=config.MYSQL_PORT, user=config.MYSQL_USER,
                  password=config.MYSQL_PASSWORD, charset="utf8mb4", autocommit=True,
                  connect_timeout=10, read_timeout=60, write_timeout=30,
                  cursorclass=pymysql.cursors.DictCursor,
                  init_command="SET SESSION TRANSACTION READ ONLY")
    if config.MYSQL_SSL_CERT and config.MYSQL_SSL_KEY and \
            os.path.exists(config.MYSQL_SSL_CERT) and os.path.exists(config.MYSQL_SSL_KEY):
        ca = config.MYSQL_SSL_CA if config.MYSQL_SSL_CA and os.path.exists(config.MYSQL_SSL_CA) else None
        ctx = ssl.create_default_context(cafile=ca)
        # The server certificate is self-issued on an IP address, so it is
        # pinned by the CA file rather than by hostname.
        ctx.check_hostname = False
        if not ca:
            ctx.verify_mode = ssl.CERT_NONE
        ctx.load_cert_chain(config.MYSQL_SSL_CERT, config.MYSQL_SSL_KEY)
        kwargs["ssl"] = ctx
    return pymysql.connect(**kwargs)


def _conn():
    c = getattr(_local, "conn", None)
    if c is not None:
        try:
            c.ping(reconnect=False)
            return c
        except Exception:  # noqa: BLE001 - reconnect below
            _local.conn = None
    c = _connect()
    _local.conn = c
    return c


def _iso(v):
    try:
        return v.isoformat(sep=" ")          # datetime
    except TypeError:
        return v.isoformat()                 # date / time


def query(sql, limit=500, timeout_ms=20000):
    """Rows (list of dicts) of one read-only SELECT."""
    if not _SELECT_RE.match(sql) or ";" in sql:
        raise DirectDBError("Only a single SELECT is allowed.")
    sql = re.sub(r"^\s*SELECT\b", f"SELECT /*+ MAX_EXECUTION_TIME({int(timeout_ms)}) */",
                 sql, count=1, flags=re.IGNORECASE)
    import pymysql
    try:
        conn = _conn()
        with conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchmany(limit)
    except (pymysql.MySQLError, OSError, ssl.SSLError) as exc:
        _local.conn = None
        raise DirectDBError(str(exc)) from exc
    return [{k: (_iso(v) if hasattr(v, "isoformat") else v) for k, v in r.items()}
            for r in rows]


def ping():
    """(ok, detail) for the dashboard."""
    if not configured():
        return False, "not configured"
    try:
        row = query("SELECT CURRENT_TIMESTAMP AS now_ts, @@transaction_read_only AS ro", limit=1)[0]
        return True, f"read-only={row.get('ro')}, server time {row.get('now_ts')}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:200]
