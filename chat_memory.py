"""
Chat history as context (owner, 19-Dec-2026: "Build Chat History as context
history for messagers").

Three layers, per chat (a person's own number, or person-in-a-group):

  1. Recent turns  - the last HISTORY_TURNS exchanges of the last
                     HISTORY_MAX_AGE_MIN minutes go with every question
                     (store.get_history, unchanged).
  2. Person notes  - a short running summary of the person, rewritten in the
                     background every PROFILE_EVERY answered exchanges from the
                     old notes + their recent exchanges: preferred language and
                     format, the projects / FMS / people they usually ask about,
                     recurring requests, open follow-ups. Sent with every
                     question so the bot "knows" them beyond the recent turns.
  3. Look-back     - the chat_history tool searches the person's own earlier
                     questions and answers (kept for good unless HISTORY_KEEP_DAYS is set).

Only the person's own conversation is ever used for them; notes never hold
personal fields (phone numbers, DOB, salary, addresses) or secrets.
"""

import logging
import threading
import time

import config
import store

log = logging.getLogger("memory")

def _when(at, fmt="%d %b %H:%M"):
    from datetime import datetime

    import tasks
    return datetime.fromtimestamp(at, tasks.TZ).strftime(fmt)


PROFILE_KEY = "profile."
COUNT_KEY = "profile_n."
MAX_NOTES = 1200            # characters
_running = set()
_guard = threading.Lock()

NOTES_PROMPT = """You keep short working notes about one employee who uses a WhatsApp assistant \
for their work tasks at Alcove Realty, so the assistant can serve them better next time.

Rewrite the notes from the OLD NOTES and the RECENT EXCHANGES below. Keep only what helps \
answer this person's future questions:
- language / script they write in and want replies in; preferred format (short, table, PDF, Excel)
- their role as it shows (what they work on), projects, FMS, sources and people they usually ask about
- recurring requests (e.g. "every morning asks for today's checklist and marks it done")
- things in progress or promised that may come up again (open follow-ups), with dates
- corrections they gave the assistant ("the HOD of X is Y", "call it Master PC")

Rules: plain bullet lines, at most 12 bullets, under 1000 characters in total. Facts from the \
exchanges only, no guesses. Never include phone numbers, e-mail addresses, dates of birth, \
salary, addresses, ID numbers, passwords, keys or anything secret. Drop notes that are stale \
or contradicted. Reply with the notes only."""


def notes(key):
    """The person's notes, or ''."""
    v = store.get(PROFILE_KEY + key)
    return (v or {}).get("text", "") if isinstance(v, dict) else ""


def _exchanges(key, n=30):
    rows = store.conn().execute(
        "SELECT at, role, text FROM history WHERE phone = ? ORDER BY id DESC LIMIT ?", (key, n * 2)).fetchall()
    return list(reversed(rows))


def _rewrite(key, name):
    try:
        import assistant
        old = notes(key)
        lines = []
        for r in _exchanges(key):
            who = "Employee" if r["role"] == "user" else "Assistant"
            when = _when(r["at"])
            lines.append(f"[{when}] {who}: {(r['text'] or '')[:700]}")
        if not lines:
            return
        msg = (f"EMPLOYEE: {name}\n\nOLD NOTES:\n{old or '(none yet)'}\n\nRECENT EXCHANGES:\n"
               + "\n".join(lines))
        resp = assistant._anthropic().messages.create(
            model=config.CLAUDE_MODEL, max_tokens=2000, system=NOTES_PROMPT,
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": msg}])
        import spend
        spend.record(resp, config.CLAUDE_MODEL)
        if getattr(resp, "stop_reason", "") == "refusal":
            return
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
        if text:
            store.put(PROFILE_KEY + key, {"text": text[:MAX_NOTES], "at": time.time()})
    except Exception:  # noqa: BLE001 - notes are a nicety; never break an answer
        log.warning("could not update notes for a chat", exc_info=True)
    finally:
        with _guard:
            _running.discard(key)


def after_exchange(key, name, wait=False):
    """Count an answered exchange; every PROFILE_EVERY, rewrite the notes in
    the background (wait=True runs it inline, for tests)."""
    if not config.CHAT_PROFILES:
        return
    n = int(store.get(COUNT_KEY + key) or 0) + 1
    store.put(COUNT_KEY + key, n)
    if n % max(1, config.PROFILE_EVERY) and notes(key):
        return                           # not due (a first note is written after the first exchange)
    with _guard:
        if key in _running:
            return
        _running.add(key)
    if wait:
        _rewrite(key, name)
    else:
        threading.Thread(target=_rewrite, args=(key, name), name="ea-notes", daemon=True).start()


def search(key, query="", days=30, limit=20):
    """The person's own earlier exchanges (newest first), optionally only those
    whose question or answer contains all the query's words."""
    keep = config.HISTORY_KEEP_DAYS or 36500             # 0 = lifetime
    days = max(1, min(int(days or 30), keep))
    rows = store.conn().execute(
        "SELECT at, role, text FROM history WHERE phone = ? AND at >= ? ORDER BY id",
        (key, time.time() - days * 86400)).fetchall()
    pairs, cur = [], None
    for r in rows:
        if r["role"] == "user":
            cur = {"at": r["at"], "asked": r["text"] or "", "answer": ""}
            pairs.append(cur)
        elif cur is not None:
            cur["answer"] = ((cur["answer"] + "\n") if cur["answer"] else "") + (r["text"] or "")
    words = [w for w in (query or "").lower().split() if len(w) > 1]
    if words:
        pairs = [p for p in pairs if all(w in (p["asked"] + " " + p["answer"]).lower() for w in words)]
    pairs = list(reversed(pairs))[:max(1, min(int(limit or 20), 50))]
    return {"found": len(pairs), "days": days,
            "exchanges": [{"when": _when(p["at"], "%d %b %Y %H:%M"),
                           "asked": p["asked"][:500], "answer": p["answer"][:1200]} for p in pairs]}
