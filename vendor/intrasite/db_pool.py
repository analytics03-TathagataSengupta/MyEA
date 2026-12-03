"""db_pool -- reuse MySQL connections instead of opening one per call.

Why (07-Nov-2026): MySQL moved off the app server; every round trip to it now
costs ~27 ms over the VPN, and opening a connection costs 4-5 of them (TCP,
greeting, auth, init_command, autocommit) -- ~120-240 ms before the first
query. The app opened a fresh connection per request (flask_mysqldb), per
get_pymysql_connection() call (40 call sites) and per fms_common._conn() call
(59), so one dashboard load opened dozens to hundreds: production MySQL counted
~10 new connections a second.

How: callers keep their code exactly as it is. They get a proxy that behaves
like the real connection; its close() hands the connection back here instead
of closing it. On the way back:
  * rollback() -- ends whatever transaction the caller left open, so the next
    caller never inherits uncommitted work, and (REPEATABLE READ) starts a
    fresh snapshot instead of reading data as of the previous caller's start
  * a connection that errors on rollback is discarded, never reused
On the way out:
  * a connection idle for more than PING_AFTER seconds is ping()ed first (one
    round trip) and discarded if the server dropped it
  * connections idle for more than MAX_IDLE seconds are closed, not reused

Pools are per process (gunicorn workers do not share them) and per
(kind, database), so a connection opened for database X is only handed to
callers asking for X. Thread-safe: each connection is used by one caller at a
time. Nothing here changes autocommit, isolation or session settings.
"""
import threading
import time

MAX_IDLE_CONNS = 8          # kept per pool; more callers at once just open more
PING_AFTER = 60             # seconds idle before a connection is checked
MAX_IDLE = 300              # seconds idle before a connection is closed instead

_lock = threading.Lock()
_pools = {}                 # key -> [(raw connection, idle since)]
STATS = {"opened": 0, "reused": 0, "discarded": 0}


class PooledConnection:
    """Looks like the driver's connection; close() returns it to the pool."""

    __slots__ = ("_raw", "_key", "_released")

    def __init__(self, raw, key):
        self._raw = raw
        self._key = key
        self._released = False

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def close(self):
        if self._released:
            return
        self._released = True
        _release(self._key, self._raw)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # pymysql's own __exit__ closes the connection; so do we (= give back)
        self.close()
        return False

    def __del__(self):
        # a caller that never closes: give the connection back when the proxy dies
        try:
            if not self._released:
                self.close()
        except Exception:
            pass


def _close_quietly(raw):
    try:
        raw.close()
    except Exception:
        pass


def _release(key, raw):
    try:
        raw.rollback()
    except Exception:
        STATS["discarded"] += 1
        _close_quietly(raw)
        return
    with _lock:
        idle = _pools.setdefault(key, [])
        if len(idle) < MAX_IDLE_CONNS:
            idle.append((raw, time.time()))
            return
    _close_quietly(raw)


def acquire(key, factory):
    """A PooledConnection for `key`; `factory()` opens a new raw one when needed."""
    now = time.time()
    while True:
        with _lock:
            idle = _pools.get(key)
            item = idle.pop() if idle else None
        if item is None:
            break
        raw, since = item
        age = now - since
        if age > MAX_IDLE:
            STATS["discarded"] += 1
            _close_quietly(raw)
            continue
        if age > PING_AFTER:
            try:
                raw.ping()
            except Exception:
                STATS["discarded"] += 1
                _close_quietly(raw)
                continue
        STATS["reused"] += 1
        return PooledConnection(raw, key)
    STATS["opened"] += 1
    return PooledConnection(factory(), key)


def clear():
    """Close every idle connection (tests, or after a database restart)."""
    with _lock:
        items = [it for v in _pools.values() for it in v]
        _pools.clear()
    for raw, _ in items:
        _close_quietly(raw)
