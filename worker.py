"""
Background poller: reads the gateway's event feed with a stored cursor and
hands each new message to bot.handle_event on a small thread pool.

The cursor (nextAfter) is saved only after a page has been handed over, and
bot.py claims each waKey once, so a restart never answers twice and never
skips a message. Only one poller may run per database: a lock file guards it
(gunicorn with several workers starts it in one of them).
"""

import fcntl
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import bot
import config
import store
import whatsapp

log = logging.getLogger("worker")
_K_CURSOR = f"wa.cursor.{config.WA_PHONE_ID}"   # per phone: a new number starts fresh
_K_STATE = "wa.poller"      # shared, so every gunicorn worker's dashboard sees it
_state = {"running": False, "last_ok": None, "last_error": None}
_lock_file = None


_STALE = 180                # no poll cycle for this long = the poller is hung
_beat = {"t": time.time()}  # last finished poll cycle, in this process


def _publish():
    _beat["t"] = time.time()
    try:
        store.put(_K_STATE, dict(_state, heartbeat=_beat["t"], pid=os.getpid()))
    except Exception as exc:  # noqa: BLE001 - a store hiccup must not kill polling
        log.warning("poller state not saved: %s", exc)


def status():
    """The poller's state as the polling process last wrote it. A heartbeat
    older than a minute means no process is polling."""
    st = store.get(_K_STATE) or {}
    alive = bool(st.get("running")) and time.time() - (st.get("heartbeat") or 0) < 60
    return {"running": alive, "last_ok": st.get("last_ok"), "last_error": st.get("last_error"),
            "cursor": store.get(_K_CURSOR)}


def _skip_backlog():
    """First start (no cursor yet): move the cursor to the end of the feed
    without answering anything, so the bot never replies to messages that
    arrived before it was switched on."""
    after, skipped = 0, 0
    while True:
        page = whatsapp.fetch_events(after, limit=500)
        skipped += len(page.get("events", []))
        if page.get("nextAfter") is not None:
            after = page["nextAfter"]
        if not page.get("hasMore"):
            break
    store.put(_K_CURSOR, after)
    log.info("first start: skipped %d earlier events, cursor %s", skipped, after)


def _loop():
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ea-msg")
    last_prune = 0
    while True:
        try:
            if not config.WA_TOKEN:
                _state["last_error"] = "WA_TOKEN is empty"
                _publish()
                time.sleep(30)
                continue
            if store.get(_K_CURSOR) is None:
                _skip_backlog()
            page = whatsapp.fetch_events(store.get(_K_CURSOR))
            for ev in page.get("events", []):
                pool.submit(bot.handle_event, ev)
            if page.get("nextAfter") is not None:
                store.put(_K_CURSOR, page["nextAfter"])
            _state["last_ok"], _state["last_error"] = time.time(), None
            _publish()
            if time.time() - last_prune > 86400:
                store.prune_history()
                last_prune = time.time()
            if page.get("hasMore"):
                continue
        except Exception as exc:  # noqa: BLE001 - keep polling
            _state["last_error"] = str(exc)[:300]
            _publish()
            log.warning("poll failed: %s", exc)
            time.sleep(10)
        time.sleep(config.WA_POLL_SECONDS)


def _supervised():
    """Runs the poll loop for good: if it ever stops, it starts again."""
    while True:
        try:
            _loop()
        except BaseException as exc:  # noqa: BLE001 - the loop must never end
            log.error("poll loop stopped (%s); restarting", exc)
            time.sleep(5)


def _watchdog():
    """A poller with no finished cycle for _STALE seconds is hung (a call that
    never returns). Exit this process: gunicorn starts a fresh worker, and the
    other worker, waiting on the lock, takes over polling at once."""
    while True:
        time.sleep(30)
        if time.time() - _beat["t"] > _STALE:
            log.error("poller hung for %ds; restarting this worker", int(time.time() - _beat["t"]))
            os._exit(3)


def _take_over():
    _state["running"] = True
    _publish()
    threading.Thread(target=_supervised, name="ea-poller", daemon=True).start()
    threading.Thread(target=_watchdog, name="ea-poller-watchdog", daemon=True).start()
    log.info("poller started (pid %s)", os.getpid())
    import scheduler
    scheduler.start()                  # feature jobs run in the poller's process only


def _standby():
    """In the worker that did not get the lock: wait for it. The lock frees the
    moment the polling process ends, so polling never stays off."""
    while True:
        time.sleep(10)
        try:
            fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            continue
        _take_over()
        return


def start():
    """Starts the poller once per machine (file lock), if polling is on. A
    worker that does not get the lock stands by and takes over if the polling
    worker ends."""
    global _lock_file
    if config.WA_INBOUND_MODE != "poll" or _lock_file is not None:
        return False
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _lock_file = open(config.DB_PATH.parent / "poller.lock", "w")
    try:
        fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        threading.Thread(target=_standby, name="ea-poller-standby", daemon=True).start()
        return False            # another process polls; this one stands by
    _take_over()
    return True
