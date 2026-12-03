"""
The bot's write path (owner's choice, 03-Dec-2026: the bot writes the
database directly). Everything else in the bot reads through a forced
read-only session (db_direct); only this module opens a writable one, and
only the fixed statements in actions.py run on it: never SQL from a model.

Where a portal already owns the rules, the bot runs the portal's own code
in-process instead of re-implementing it (vendor/, refreshed by
tools/sync_vendor.sh):

  * FMS raise / submit: New Intrasite V2's FMS Engine (fms_raise, fms_submit:
    permissions, required fields, decision branches, next doer, working-hour
    deadlines, task_updates, audit). It expects a Flask app context carrying
    MYSQL_HOST/USER/PASSWORD, which engine() provides.
  * Leave: HRMS People's handbook rules (core/policy.py), given a tiny `db`
    adapter over this connection.

Writes need MySQL reachable with the app login (MYSQL_*), i.e. the deployed
bot on the server; the laptop has no write path and says so.
"""

import contextlib
import logging
import sys
import threading
import types
from pathlib import Path

import pymysql
from pymysql.cursors import DictCursor

import config

log = logging.getLogger("writes")
VENDOR = Path(__file__).resolve().parent / "vendor"


class WriteError(Exception):
    """A refusal or failure to show the asker as it is."""


def enabled():
    return bool(config.WRITES_ENABLED and config.MYSQL_HOST and config.MYSQL_USER)


def _connect(database="alcovedb_2024"):
    if not enabled():
        raise WriteError("Creating records is not available here (no database write access).")
    ssl = None
    if config.MYSQL_SSL_CA and Path(config.MYSQL_SSL_CA).exists():
        ssl = {"ca": config.MYSQL_SSL_CA}
        if config.MYSQL_SSL_CERT and Path(config.MYSQL_SSL_CERT).exists():
            ssl.update(cert=config.MYSQL_SSL_CERT, key=config.MYSQL_SSL_KEY)
    return pymysql.connect(host=config.MYSQL_HOST, port=config.MYSQL_PORT, user=config.MYSQL_USER,
                           password=config.MYSQL_PASSWORD, database=database, charset="utf8mb4",
                           cursorclass=DictCursor, autocommit=False, connect_timeout=10,
                           read_timeout=30, write_timeout=30, ssl=ssl,
                           init_command="SET time_zone = '+05:30'")


@contextlib.contextmanager
def tx():
    """One transaction: commit on success, roll back on any error."""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ── HRMS policy (vendor/hrms/policy.py) over this connection ────────────────
_local = threading.local()


def _hrms_db_module():
    """The `db` module HRMS code imports: query_one / query_all / execute on
    the transaction currently open in hrms_tx(), else a fresh read."""
    m = types.ModuleType("db")

    def _run(sql, params, fetch):
        cur = getattr(_local, "cur", None)
        if cur is not None:
            cur.execute(sql, params)
            return fetch(cur)
        with tx() as c:
            c.execute(sql, params)
            return fetch(c)

    m.query_all = lambda sql, params=(): _run(sql, params, lambda c: list(c.fetchall()))
    m.query_one = lambda sql, params=(): _run(sql, params, lambda c: c.fetchone())
    m.execute = lambda sql, params=(), commit=True: _run(sql, params, lambda c: c.lastrowid)
    return m


_policy = None


def hrms_policy():
    global _policy
    if _policy is None:
        sys.modules.setdefault("db", _hrms_db_module())
        path = str(VENDOR / "hrms")
        if path not in sys.path:
            sys.path.insert(0, path)
        import policy as p          # vendor/hrms/policy.py
        _policy = p
    return _policy


@contextlib.contextmanager
def hrms_tx():
    """A transaction that HRMS policy calls (db.query_one …) also run in."""
    with tx() as cur:
        _local.cur = cur
        try:
            yield cur
        finally:
            _local.cur = None


# ── FMS Engine (vendor/intrasite/fms_engine.py) ─────────────────────────────
_engine = None
_app = None
_engine_lock = threading.Lock()


def _flask_app():
    global _app
    if _app is None:
        from flask import Flask
        _app = Flask("intrasite_engine")
        _app.secret_key = config.SECRET_KEY or "bot-engine-context"
        _app.config.update(MYSQL_HOST=config.MYSQL_HOST, MYSQL_USER=config.MYSQL_USER,
                           MYSQL_PASSWORD=config.MYSQL_PASSWORD)
    return _app


def engine():
    """The FMS Engine module. Call its functions inside engine_ctx()."""
    global _engine
    with _engine_lock:
        if _engine is None:
            if not enabled():
                raise WriteError("FMS actions are not available here (no database write access).")
            path = str(VENDOR / "intrasite")
            if path not in sys.path:
                sys.path.insert(0, path)
            with _flask_app().app_context():
                import fms_engine as e
            _engine = e
    return _engine


@contextlib.contextmanager
def engine_ctx(emp_code=""):
    """App + request context so the engine's helpers that read the session
    (fms_common._emp) see the asker."""
    app = _flask_app()
    with app.test_request_context("/bot"):
        from flask import session
        session["emp_code"] = emp_code
        yield engine()
