"""db_pool -- reuse MySQL connections instead of opening one per call.

Why (07-Nov-2026): MySQL moved off the app server; every round trip to it now
costs ~27 ms over the VPN, and opening a connection costs 4-5 of them (TCP,
greeting, auth, init_command, autocommit) -- ~120-240 ms before the first
query. The app opened a fresh connection per request (flask_mysqldb), per
get_pymysql_connection() call (40 call sites) and per fms_common._conn() call
(59), so one dashboard load opened dozens to hundreds: production MySQL counted
~10 new connections a second.

Why the cap (26-Nov-2026): on 24/25-Nov the DB server's disk filled and every
query stalled. Each waiting request then opened ANOTHER connection ("more
callers at once just open more"), so the app alone drove MySQL to its 151
connection limit and everything -- other apps, monitoring, admin logins -- was
refused for ~10 hours. Now each process holds at most MAX_OPEN connections;
past that a caller waits up to WAIT seconds for one to come back and then gets
PoolExhausted (a fast, clear error) instead of adding to the pile.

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
A background thread (one per process) also closes connections idle for more
than MAX_IDLE, so a pool nobody asks for again does not keep its connections
open for hours.

Pools are per process (gunicorn workers do not share them) and per
(kind, database), so a connection opened for database X is only handed to
callers asking for X. The MAX_OPEN cap counts every connection this process
has open (idle + in use) across all pools; when it is reached, an idle
connection of ANOTHER pool is closed to make room before anyone waits.
Thread-safe: each connection is used by one caller at a time. Nothing here
changes autocommit, isolation or session settings.

Settings (environment, read once at import):
  DB_POOL_MAX_OPEN   per-process cap on open connections      (default 32)
  DB_POOL_WAIT       seconds a caller waits at the cap         (default 15)
  DB_POOL_MAX_IDLE   seconds before an idle connection closes  (default 120)
"""
import os
import threading
import time


def _env_int(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


MAX_OPEN = _env_int("DB_POOL_MAX_OPEN", 32)     # per process, all pools together
WAIT = _env_int("DB_POOL_WAIT", 15)             # seconds a caller waits at the cap
MAX_IDLE_CONNS = 3          # idle connections kept per pool
PING_AFTER = 60             # seconds idle before a connection is checked
MAX_IDLE = _env_int("DB_POOL_MAX_IDLE", 120)    # seconds idle before it is closed
REAP_EVERY = 30             # seconds between background sweeps

# RLock: a PooledConnection the caller never closed is returned from __del__,
# and garbage collection can run while this same thread already holds the lock.
_lock = threading.RLock()
_cond = threading.Condition(_lock)
_pools = {}                 # key -> [(raw connection, idle since)]
_open = 0                   # connections this process holds open (idle + in use)
_reaper_pid = None
STATS = {"opened": 0, "reused": 0, "discarded": 0, "reaped": 0, "waited": 0, "exhausted": 0}


class PoolExhausted(Exception):
    """Every connection this process may hold is in use and none came back in time."""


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


def _drop(raw, stat="discarded"):
    """Close a connection this process counted as open, and free its slot."""
    global _open
    STATS[stat] += 1
    _close_quietly(raw)
    with _cond:
        _open = max(0, _open - 1)
        _cond.notify()


def _release(key, raw):
    try:
        raw.rollback()
    except Exception:
        _drop(raw)
        return
    with _cond:
        idle = _pools.setdefault(key, [])
        if len(idle) < MAX_IDLE_CONNS:
            idle.append((raw, time.time()))
            _cond.notify_all()      # a waiter for this pool can take it
            return
    _drop(raw)


def _take_idle(key, now):
    """A usable idle connection of `key`, or None."""
    while True:
        with _lock:
            idle = _pools.get(key)
            item = idle.pop() if idle else None
        if item is None:
            return None
        raw, since = item
        age = now - since
        if age > MAX_IDLE:
            _drop(raw)
            continue
        if age > PING_AFTER:
            try:
                raw.ping()
            except Exception:
                _drop(raw)
                continue
        return raw


def _oldest_idle_other_locked(key):
    """Remove and return the oldest idle connection of another pool (lock held)."""
    best = None
    for k, idle in _pools.items():
        if k == key or not idle:
            continue
        if best is None or idle[0][1] < _pools[best][0][1]:
            best = k
    return _pools[best].pop(0)[0] if best is not None else None


def _reap_loop():
    while True:
        time.sleep(REAP_EVERY)
        cutoff = time.time() - MAX_IDLE
        old = []
        with _lock:
            for k, idle in _pools.items():
                keep = [it for it in idle if it[1] >= cutoff]
                old.extend(it[0] for it in idle if it[1] < cutoff)
                idle[:] = keep
        for raw in old:
            _drop(raw, "reaped")


def _ensure_reaper():
    """Start the sweeper once per process (gunicorn forks after import)."""
    global _reaper_pid
    pid = os.getpid()
    if _reaper_pid == pid:
        return
    with _lock:
        if _reaper_pid == pid:
            return
        _reaper_pid = pid
    threading.Thread(target=_reap_loop, name="db_pool-reaper", daemon=True).start()


def acquire(key, factory):
    """A PooledConnection for `key`; `factory()` opens a new raw one when needed.

    Raises PoolExhausted when this process already holds MAX_OPEN connections
    and none is given back within WAIT seconds."""
    global _open
    _ensure_reaper()
    deadline = time.time() + WAIT
    waited = False
    while True:
        raw = _take_idle(key, time.time())
        if raw is not None:
            STATS["reused"] += 1
            return PooledConnection(raw, key)
        victim = None
        with _cond:
            if _pools.get(key):
                continue                    # one came back meanwhile: take it
            if _open < MAX_OPEN:
                _open += 1                  # reserve the slot, open outside the lock
                break
            victim = _oldest_idle_other_locked(key)
            if victim is None:
                left = deadline - time.time()
                if left <= 0:
                    STATS["exhausted"] += 1
                    raise PoolExhausted(
                        "database busy: this worker already has %d connections in use "
                        "(DB_POOL_MAX_OPEN) and none was free within %d s" % (MAX_OPEN, WAIT))
                if not waited:
                    waited = True
                    STATS["waited"] += 1
                _cond.wait(left)
                continue
        _drop(victim)                       # frees a slot; loop round to claim it
    try:
        raw = factory()
    except BaseException:
        with _cond:
            _open = max(0, _open - 1)
            _cond.notify()
        raise
    STATS["opened"] += 1
    return PooledConnection(raw, key)


def clear():
    """Close every idle connection (tests, or after a database restart)."""
    with _lock:
        items = [it for v in _pools.values() for it in v]
        _pools.clear()
    for raw, _ in items:
        _drop(raw)


def status():
    """Counters for a health page or a log line."""
    with _lock:
        idle = sum(len(v) for v in _pools.values())
        return dict(STATS, open=_open, idle=idle, in_use=_open - idle,
                    max_open=MAX_OPEN, pools=len(_pools))
