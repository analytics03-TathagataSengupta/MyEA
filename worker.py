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
_K_CURSOR = "wa.cursor"
_state = {"running": False, "last_ok": None, "last_error": None}
_lock_file = None


def status():
    return dict(_state, cursor=store.get(_K_CURSOR))


def _loop():
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ea-msg")
    last_prune = 0
    while True:
        try:
            if not config.WA_TOKEN:
                _state["last_error"] = "WA_TOKEN is empty"
                time.sleep(30)
                continue
            page = whatsapp.fetch_events(store.get(_K_CURSOR))
            for ev in page.get("events", []):
                pool.submit(bot.handle_event, ev)
            if page.get("nextAfter") is not None:
                store.put(_K_CURSOR, page["nextAfter"])
            _state["last_ok"], _state["last_error"] = time.time(), None
            if time.time() - last_prune > 86400:
                store.prune_history()
                last_prune = time.time()
            if page.get("hasMore"):
                continue
        except Exception as exc:  # noqa: BLE001 - keep polling
            _state["last_error"] = str(exc)[:300]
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
    threading.Thread(target=_loop, name="ea-poller", daemon=True).start()
    log.info("poller started")
    return True
