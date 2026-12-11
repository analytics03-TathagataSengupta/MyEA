"""
Scheduled sends of the feature plug-ins (features.Job): morning PC lists,
the Saturday EM summary, unit-hold expiry reminders ...

Runs in the process that holds the poller lock (worker.start), so a job never
runs twice on one machine. Each job runs at most once per job.key(now)
(default: once a day); the last key is kept in the store, so a restart in the
same minute does not repeat it.
"""

import logging
import threading
import time

import config
import store
import tasks

log = logging.getLogger("scheduler")
_started = False


def _tick():
    import features
    now = tasks.now()
    off = store.jobs_off()                    # switched off by the owner on WhatsApp
    for job in features.jobs():
        try:
            if "*" in off or job.name in off:
                continue
            if not job.when(now):
                continue
            k = f"job.{job.name}"
            key = job.key(now)
            if store.get(k) == key:
                continue
            store.put(k, key)                 # claim first: never twice, even if it fails midway
            log.info("job %s (%s) starting", job.name, key)
            job.run(now)
        except Exception:  # noqa: BLE001 - one job must not stop the others
            log.exception("job %s failed", job.name)


def _loop():
    while True:
        try:
            _tick()
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        time.sleep(60 - time.time() % 60 + 1)


def start():
    global _started
    if _started or not getattr(config, "JOBS_ENABLED", True):
        return False
    _started = True
    threading.Thread(target=_loop, name="ea-scheduler", daemon=True).start()
    log.info("scheduler started")
    return True
