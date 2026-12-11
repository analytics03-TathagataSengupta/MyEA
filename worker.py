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


def _publish():
    store.put(_K_STATE, dict(_state, heartbeat=time.time()))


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


def start():
    """Starts the poller once per machine (file lock), if polling is on."""
    global _lock_file
    if config.WA_INBOUND_MODE != "poll" or _state["running"]:
        return False
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _lock_file = open(config.DB_PATH.parent / "poller.lock", "w")
    try:
        fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False            # another process polls
    _state["running"] = True
    _publish()
    threading.Thread(target=_loop, name="ea-poller", daemon=True).start()
    log.info("poller started")
    import scheduler
    scheduler.start()                  # feature jobs run in the poller's process only
    return True
