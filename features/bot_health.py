"""
Bot health: WhatsApp alerts to the bot's owner(s) when something is wrong,
and a one-line morning digest. No tools; two jobs.

JOB bot_health_watch (every 10 minutes; job.key = the 10-minute slot).
Checks, each alerted at most once an hour (store kv "health.alerted"):

  gateway_down     the gateway API cannot be reached (number_status fails)
  gateway_status   number status is not 'active' (relink_required / linking /
                   disabled): re-link the bot phone in WhatsApp > Linked devices
  not_connected    connected = false for more than 5 min (disconnectedSince):
                   bot phone's internet / battery / Linked devices
  reconnects       more than BOT_HEALTH_MAX_RECONNECTS (3) new sessions in the
                   last hour. Counted from the change of connectedSince between
                   our 10-minute samples (the API has no reconnect counter, and
                   number.status events would need a second event cursor), so
                   it can undercount, never overcount.
  send_queue       gateway outbox has > BOT_HEALTH_QUEUE_MAX (200) waiting or the oldest
                   > BOT_HEALTH_QUEUE_AGE_MIN (15) min. The number also carries every app's
                   notifications (18-Dec-2026), so bursts are normal; the bot's own
                   replies go out first (priority high).
  poller           this app's poller is not running, or failing for > 5 min
  errors           >= BOT_HEALTH_MAX_ERRORS (3) 'error' outcomes in 30 min
  late             >= BOT_HEALTH_LATE_COUNT (2) messages that arrived >= 10 min
                   late, or any skipped 'too old', in 30 min
  stuck            a message still 'processing' after BOT_HEALTH_STUCK_MIN (10) min
                   (looked back 6 h only)
  loop_guard       the loop guard silenced someone in the last 30 min
  quiet            no inbound message for BOT_HEALTH_QUIET_H (2) h inside
                   working hours (Mon-Sat, BOT_HEALTH_WORK_HOURS "10-19")

New problems of one run go out as one short message. When a gateway / poller
problem that was alerted clears, one "back to normal" line follows.

JOB bot_daily_digest (09:00-09:59, once a day): "Bot yesterday: N messages
from P people: A answered, S silent, K skipped, E errors."

Recipients: config.ADMIN_PHONES plus the WhatsApp number of each
config.OWNER_CODES employee (actions.employee). Messages to the owner only.

Env (both default ON, since they only ever message the owner):
  BOT_HEALTH_ALERTS=1    the watch job
  BOT_DAILY_DIGEST=1     the morning digest
  BOT_HEALTH_MAX_RECONNECTS=3  BOT_HEALTH_MAX_ERRORS=3  BOT_HEALTH_LATE_COUNT=2
  BOT_HEALTH_STUCK_MIN=10      BOT_HEALTH_QUIET_H=2     BOT_HEALTH_WORK_HOURS=10-19
  BOT_HEALTH_QUEUE_MAX=200     BOT_HEALTH_QUEUE_AGE_MIN=15
"""

import logging
import os
import re
from datetime import datetime, timedelta

import config
import features
import store
from features import owner_admin as oa

log = logging.getLogger("features.bot_health")

NAME = "bot_health"
PROMPT = ""
TOOLS = []
ACTIONS = {}

ALERTED_KEY = "health.alerted"        # {problem: epoch of the last alert}
SESSIONS_KEY = "health.sessions"      # {"last": connectedSince, "changes": [epoch, ...]}
REPEAT_S = 3600
WINDOW_S = 30 * 60
RECOVERABLE = {"gateway_down", "gateway_status", "not_connected", "poller"}
_LATE_RX = re.compile(r"arrived (\d+) min late")


def _flag(name, default="1"):
    return (os.environ.get(name, default) or default).strip().lower() in ("1", "true", "yes", "on")


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _work_hours():
    m = re.match(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*$", os.environ.get("BOT_HEALTH_WORK_HOURS", "10-19"))
    return (int(m.group(1)), int(m.group(2))) if m else (10, 19)


def _iso_ts(v):
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() if v else None
    except ValueError:
        return None


# ── checks: each returns [(problem, text)] ──────────────────────────────────
def check_gateway(now_ts):
    import whatsapp
    out = []
    try:
        st = whatsapp.number_status()
    except Exception as exc:  # noqa: BLE001
        return [("gateway_down", f"WhatsApp gateway not reachable ({str(exc)[:80]}). "
                                 "Check: gateway service / server internet.")]
    status = st.get("status")
    if status and status != "active":
        hint = {"relink_required": "WhatsApp logged the bot's number out. Check: open WhatsApp on the bot "
                                   "phone > Linked devices, and link the gateway again (portal QR).",
                "linking": "the number is waiting to be linked. Check: scan the QR in the gateway portal "
                           "from the bot phone (Linked devices).",
                "disabled": "the number is disabled in the gateway portal."}.get(status, "Check the gateway portal.")
        out.append(("gateway_status", f"Bot number status is '{status}': {hint}"))
    elif st.get("connected") is False:
        since = _iso_ts(st.get("disconnectedSince"))
        down_min = int((now_ts - since) // 60) if since else None
        if down_min is None or down_min >= 5:
            out.append(("not_connected", "Bot number is not connected to WhatsApp"
                        + (f" for {down_min} min" if down_min is not None else "")
                        + ". Check: bot phone switched on with internet; WhatsApp > Linked devices."))
    # reconnects: a new connectedSince = a new session
    cs = st.get("connectedSince")
    sess = store.get(SESSIONS_KEY) or {}
    changes = [t for t in (sess.get("changes") or []) if now_ts - t < 3600]
    if cs and sess.get("last") and cs != sess["last"]:
        changes.append(now_ts)
    store.put(SESSIONS_KEY, {"last": cs or sess.get("last"), "changes": changes})
    mx = _int("BOT_HEALTH_MAX_RECONNECTS", 3)
    if len(changes) > mx:
        out.append(("reconnects", f"WhatsApp reconnected {len(changes)} times in the last hour (messages may "
                                  "arrive late). Check: bot phone internet / battery saver; Linked devices."))
    try:
        h = whatsapp.number_health()
    except Exception:  # noqa: BLE001 - status already answered; health is extra
        h = {}
    q = h.get("queue") or {}
    if (q.get("size") or 0) > _int("BOT_HEALTH_QUEUE_MAX", 200) or \
            (q.get("oldestSeconds") or 0) > 60 * _int("BOT_HEALTH_QUEUE_AGE_MIN", 15):
        out.append(("send_queue", f"{q.get('size') or 0} messages waiting to be sent (oldest "
                                  f"{int((q.get('oldestSeconds') or 0) // 60)} min). Check: bot phone connection."))
    return out


def check_poller(now_ts):
    try:
        import worker
        st = worker.status()
    except Exception:  # noqa: BLE001
        return []
    if not st.get("running"):
        return [("poller", "The bot's message poller is not running: messages are not being read. "
                           "Check: restart the bot app.")]
    if st.get("last_error") and now_ts - (st.get("last_ok") or 0) > 300:
        return [("poller", f"Reading messages has been failing for "
                           f"{int((now_ts - (st.get('last_ok') or now_ts - 300)) // 60)}+ min: "
                           f"{str(st['last_error'])[:100]}")]
    return []


def check_log(now_ts, local_now):
    out = []
    rows = oa.rows_between(now_ts - WINDOW_S, now_ts + 1)
    errs = [r for r in rows if r.get("outcome") == "error"]
    if len(errs) >= _int("BOT_HEALTH_MAX_ERRORS", 3):
        out.append(("errors", f"{len(errs)} messages failed with an error in the last 30 min (last: "
                              f"{oa._trim(errs[-1].get('detail'), 70)}). Check: dashboard log / data connection."))
    late = [r for r in rows if (m := _LATE_RX.search(r.get("detail") or "")) and int(m.group(1)) >= 10]
    old = [r for r in rows if r.get("outcome") == "skipped" and (r.get("detail") or "").startswith("too old")]
    if len(late) >= _int("BOT_HEALTH_LATE_COUNT", 2) or old:
        bits = []
        if late:
            bits.append(f"{len(late)} arrived 10+ min late")
        if old:
            bits.append(f"{len(old)} skipped as too old")
        out.append(("late", "Messages are reaching the bot late (" + ", ".join(bits) + ", last 30 min). "
                            "Check: bot phone internet; WhatsApp > Linked devices."))
    loops = [r for r in rows if (r.get("detail") or "").startswith("loop guard")]
    if loops:
        who = sorted({oa._trim(r.get("name"), 30) or "someone" for r in loops})
        out.append(("loop_guard", "Loop guard went quiet for " + ", ".join(who[:3])
                                  + " (another bot replying to ours?). Check: add the number to IGNORE_PHONES."))
    stuck_s = _int("BOT_HEALTH_STUCK_MIN", 10) * 60
    stuck = store.conn().execute(
        "SELECT COUNT(*) n FROM messages_log WHERE outcome = 'processing' AND received_at < ? AND received_at >= ?",
        (now_ts - stuck_s, now_ts - 6 * 3600)).fetchone()["n"]
    if stuck:
        out.append(("stuck", f"{stuck} message(s) stuck 'processing' for {stuck_s // 60}+ min. "
                             "Check: Claude / data connection; restart the bot app if it persists."))
    # quiet in working hours
    start, end = _work_hours()
    quiet_s = _int("BOT_HEALTH_QUIET_H", 2) * 3600
    mins = local_now.hour * 60 + local_now.minute
    if local_now.weekday() < 6 and start * 60 + quiet_s // 60 <= mins < end * 60:
        last = store.conn().execute("SELECT MAX(received_at) t FROM messages_log").fetchone()["t"] or 0
        if now_ts - last >= quiet_s:
            out.append(("quiet", f"No message has reached the bot for {quiet_s // 3600}+ h in working hours. "
                                 "Check: bot phone internet; WhatsApp > Linked devices; the poller."))
    return out


# ── alerting ────────────────────────────────────────────────────────────────
def _send(text, tag):
    import whatsapp
    sent = 0
    for to in oa.owner_phones():
        try:
            whatsapp.send_text(to, text, f"ea-health-{tag}-{to[-10:]}"[:190], priority="high")
            sent += 1
        except Exception as exc:  # noqa: BLE001 - the gateway itself may be the problem
            log.warning("health alert to %s… failed: %s", to[-10:-6], exc)
    if not sent:
        log.warning("health alert not delivered (owners: %d): %s", len(oa.owner_phones()), text[:200])
    return sent


def watch_run(now):
    if not _flag("BOT_HEALTH_ALERTS"):
        return 0
    now_ts = oa._now_ts()
    problems = []
    for check in (lambda: check_gateway(now_ts), lambda: check_poller(now_ts),
                  lambda: check_log(now_ts, now)):
        try:
            problems += check()
        except Exception:  # noqa: BLE001 - one broken check must not hide the others
            log.exception("health check failed")
    alerted = store.get(ALERTED_KEY) or {}
    active = {p for p, _ in problems}
    new = [(p, t) for p, t in problems if now_ts - float(alerted.get(p) or 0) >= REPEAT_S]
    cleared = sorted(p for p in RECOVERABLE if alerted.get(p) and p not in active)
    slot = now.strftime("%Y%m%d%H%M")
    lines = []
    if new:
        lines.append("⚠️ *Bot health*")
        lines += [f"• {t}" for _, t in new]
    if cleared:
        lines.append("✅ Back to normal: " + ", ".join(p.replace("_", " ") for p in cleared) + ".")
    if not lines:
        return 0
    if _send("\n".join(lines), slot):
        for p, _ in new:
            alerted[p] = now_ts
        for p in cleared:
            alerted.pop(p, None)
        store.put(ALERTED_KEY, alerted)
    return len(new)


def digest_text(now):
    y = now.date() - timedelta(days=1)
    since = oa._local_midnight_ts(y)
    c = oa.counts(oa.rows_between(since, oa._local_midnight_ts(now.date())))
    return (f"📊 Bot yesterday ({y:%a %d %b}): {c['in']} messages from {c['unique_users']} people: "
            f"{c['answered']} answered, {c['silent']} silent, {c['skipped']} skipped, {c['errors']} errors.")


def digest_run(now):
    if not _flag("BOT_DAILY_DIGEST"):
        return 0
    return _send(digest_text(now), "digest-" + now.strftime("%Y%m%d"))


def _slot(now):
    return now.strftime("%Y-%m-%d %H:") + str(now.minute // 10)


_watch = features.Job("bot_health_watch", lambda now: _flag("BOT_HEALTH_ALERTS"), watch_run, key=_slot)
_watch.flag, _watch.flag_default = "BOT_HEALTH_ALERTS", "1"
_digest = features.Job("bot_daily_digest", lambda now: _flag("BOT_DAILY_DIGEST") and now.hour == 9, digest_run)
_digest.flag, _digest.flag_default = "BOT_DAILY_DIGEST", "1"
JOBS = [_watch, _digest]


def run(scope, phone, name, args, state):
    import tasks
    raise tasks.ScopeError("Unknown tool.")
