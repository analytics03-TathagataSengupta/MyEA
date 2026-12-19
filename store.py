"""
Local state in one SQLite file (state/assistant.db):

  kv              small settings: the gateway event cursor, the MCP OAuth
                  client registration, the encrypted MCP tokens
  messages_log    every inbound message once (keyed by waKey) and what the
                  bot did with it; the dashboard reads this
  history         the last few exchanges per chat, so follow-up questions
                  ("and tomorrow?") make sense
  phone_overrides admin-set phone → employee code, for people whose number
                  is missing or wrong in Employee_Master

Nothing from the intrasite database is stored here except the short answer
text the bot sent.
"""

import json
import sqlite3
import threading
import time

import config

_local = threading.local()
_init_lock = threading.Lock()
_initialised = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);
CREATE TABLE IF NOT EXISTS messages_log (
    wa_key      TEXT PRIMARY KEY,
    received_at REAL NOT NULL,
    phone       TEXT,
    name        TEXT,
    emp_code    TEXT,
    kind        TEXT,          -- text / voice / other
    text_in     TEXT,          -- the text, or the voice transcript
    reply       TEXT,
    outcome     TEXT,          -- replied / silent / ignored / error
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS ix_log_time ON messages_log(received_at);
CREATE TABLE IF NOT EXISTS history (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    phone   TEXT NOT NULL,
    at      REAL NOT NULL,
    role    TEXT NOT NULL,     -- user / assistant
    text    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_hist_phone ON history(phone, at);
CREATE TABLE IF NOT EXISTS phone_overrides (
    phone    TEXT PRIMARY KEY,
    emp_code TEXT NOT NULL,
    note     TEXT
);
"""


def conn() -> sqlite3.Connection:
    global _initialised
    c = getattr(_local, "conn", None)
    if c is None:
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(config.DB_PATH), timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        _local.conn = c
    if not _initialised:
        with _init_lock:
            if not _initialised:
                c.executescript(SCHEMA)
                _initialised = True
    return c


# ── kv ──────────────────────────────────────────────────────────────────────
def get(key, default=None):
    row = conn().execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["v"])
    except ValueError:
        return row["v"]


def put(key, value):
    conn().execute("INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                   (key, json.dumps(value)))


def delete(key):
    conn().execute("DELETE FROM kv WHERE k = ?", (key,))


# ── message log ─────────────────────────────────────────────────────────────
def claim_message(wa_key, phone, name, kind) -> bool:
    """Records an inbound message. False if this waKey was already handled,
    so a webhook retry or a poll overlap never answers twice."""
    try:
        conn().execute(
            "INSERT INTO messages_log (wa_key, received_at, phone, name, kind, outcome) "
            "VALUES (?, ?, ?, ?, ?, 'processing')", (wa_key, time.time(), phone, name, kind))
        return True
    except sqlite3.IntegrityError:
        return False


def finish_message(wa_key, **fields):
    allowed = {"emp_code", "text_in", "reply", "outcome", "detail", "kind"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    cols = ", ".join(f"{k} = ?" for k in sets)
    conn().execute(f"UPDATE messages_log SET {cols} WHERE wa_key = ?", (*sets.values(), wa_key))


# ── owner switches (set from WhatsApp by features/owner_admin.py) ──────────
PAUSE_KEY = "ctl.paused_until"          # epoch seconds; bot answers only owners until then
JOBS_OFF_KEY = "ctl.jobs_off"           # list of job names switched off ("*" = all)


def paused_until():
    v = get(PAUSE_KEY)
    try:
        return float(v) if v and float(v) > time.time() else None
    except (TypeError, ValueError):
        return None


def jobs_off():
    v = get(JOBS_OFF_KEY) or []
    return set(v) if isinstance(v, list) else set()


def replies_since(phone, seconds):
    """How many answers this number got recently (loop guard)."""
    row = conn().execute("SELECT COUNT(*) n FROM messages_log WHERE phone = ? AND received_at >= ? "
                         "AND outcome = 'replied'", (phone, time.time() - seconds)).fetchone()
    return row["n"] if row else 0


def recent_messages(limit=50):
    return [dict(r) for r in conn().execute(
        "SELECT * FROM messages_log ORDER BY received_at DESC LIMIT ?", (limit,))]


def counts_since(seconds):
    since = time.time() - seconds
    rows = conn().execute("SELECT outcome, COUNT(*) n FROM messages_log WHERE received_at >= ? GROUP BY outcome",
                          (since,))
    return {r["outcome"]: r["n"] for r in rows}


# ── conversation history ────────────────────────────────────────────────────
def add_history(phone, role, text):
    conn().execute("INSERT INTO history (phone, at, role, text) VALUES (?, ?, ?, ?)",
                   (phone, time.time(), role, text))


def get_history(phone, turns, max_age_min):
    since = time.time() - max_age_min * 60
    rows = conn().execute(
        "SELECT role, text FROM history WHERE phone = ? AND at >= ? ORDER BY id DESC LIMIT ?",
        (phone, since, turns * 2)).fetchall()
    rows = list(reversed(rows))
    # The conversation must start with a user turn and alternate.
    out = []
    for r in rows:
        if not out and r["role"] != "user":
            continue
        if out and out[-1]["role"] == r["role"]:
            out[-1]["content"] += "\n" + r["text"]
        else:
            out.append({"role": r["role"], "content": r["text"]})
    if out and out[-1]["role"] == "user":
        out.pop()   # an unanswered question; the new one replaces it
    return out


def prune_history(days=None):
    """Deletes history older than HISTORY_KEEP_DAYS; 0 keeps it for good."""
    days = days if days is not None else getattr(config, "HISTORY_KEEP_DAYS", 0)
    if not days:
        return
    conn().execute("DELETE FROM history WHERE at < ?", (time.time() - days * 86400,))


# ── phone overrides ─────────────────────────────────────────────────────────
def override_for(phone):
    row = conn().execute("SELECT emp_code FROM phone_overrides WHERE phone = ?", (phone,)).fetchone()
    return row["emp_code"] if row else None


def list_overrides():
    return [dict(r) for r in conn().execute("SELECT * FROM phone_overrides ORDER BY phone")]


def set_override(phone, emp_code, note=""):
    conn().execute("INSERT INTO phone_overrides (phone, emp_code, note) VALUES (?, ?, ?) "
                   "ON CONFLICT(phone) DO UPDATE SET emp_code = excluded.emp_code, note = excluded.note",
                   (phone, emp_code, note))


def remove_override(phone):
    conn().execute("DELETE FROM phone_overrides WHERE phone = ?", (phone,))
