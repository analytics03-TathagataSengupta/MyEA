"""
Settings for the Executive Assistant WhatsApp bot. Everything comes from the
environment; a local `.env` file next to this one is read first (it is
gitignored). See `.env.example` for every key.
"""

import re
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env reader: KEY=VALUE lines, # comments, optional quotes.
    Values already in the real environment win, so a service definition can
    override the file."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        os.environ.setdefault(key, val)


_load_dotenv(BASE_DIR / ".env")


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _flag(key: str, default: str = "0") -> bool:
    return _env(key, default).lower() in ("1", "true", "yes", "on")


# ── WhatsApp gateway (togetherwecan.alcoverealty.in/whatsapp) ──────────────
WA_API_BASE = _env("WA_API_BASE", "https://togetherwecan.alcoverealty.in/whatsapp").rstrip("/")
WA_PHONE_ID = _env("WA_PHONE_ID")
WA_PRODUCT_ID = _env("WA_PRODUCT_ID")
WA_TOKEN = _env("WA_TOKEN")                      # portal → API keys (wag_…)
WA_WEBHOOK_SECRET = _env("WA_WEBHOOK_SECRET")    # only if you register a webhook
# "poll" needs no public URL; "webhook" needs this app reachable from the gateway.
WA_INBOUND_MODE = _env("WA_INBOUND_MODE", "poll").lower()
WA_POLL_SECONDS = float(_env("WA_POLL_SECONDS", "3"))

# ── alcove_mcp_server (read-only intrasite data) ──────────────────────────
MCP_BASE_URL = _env("MCP_BASE_URL", "https://togetherwecan.alcoverealty.in").rstrip("/")
MCP_PATH = _env("MCP_PATH", "/mcp")
# The mailbox the bot signs in to the MCP server as. It must be a principal in
# alcove_mcp_server/policy.yaml with the `executive` role (run_query).
MCP_EXPECTED_EMAIL = _env("MCP_EXPECTED_EMAIL", "analytics3@alcoverealty.in").lower()
# Service token (no sign-in): a static bearer token minted on the MCP server
# with manage_tokens.py for MCP_EXPECTED_EMAIL's principal (`tathagata`). When set, the OAuth
# Connect flow is not used at all and a restart of the MCP server does not
# disconnect the bot. Needs ALCOVE_MCP_ALLOW_STATIC_TOKENS=1 on that server.
MCP_TOKEN = _env("MCP_TOKEN")

# ── BWMS (Billing Workflow & Monitoring System) read-only API (bwms_client.py) ──
BWMS_API_BASE = _env("BWMS_API_BASE", "https://workflow.alcoverealty.in/api/external")
BWMS_API_KEY = _env("BWMS_API_KEY")

# ── HighRise ERP (SQL Server), direct read-only (highrise_direct.py) ─────
# Empty HIGHRISE_HOST = HighRise only through the MCP server's highrise_* tools.
HIGHRISE_HOST = _env("HIGHRISE_HOST")
HIGHRISE_PORT = int(_env("HIGHRISE_PORT", "1433") or 1433)
HIGHRISE_USER = _env("HIGHRISE_USER")
HIGHRISE_PASSWORD = _env("HIGHRISE_PASSWORD")

# ── Direct MySQL (read-only) ──────────────────────────────────────────────
# auto: MySQL when configured and reachable, else the MCP server.
DATA_SOURCE = _env("DATA_SOURCE", "auto").lower()
MYSQL_HOST = _env("MYSQL_HOST")
MYSQL_PORT = int(_env("MYSQL_PORT", "3306") or 3306)
MYSQL_USER = _env("MYSQL_USER")
MYSQL_PASSWORD = _env("MYSQL_PASSWORD")
MYSQL_SSL_CA = _env("MYSQL_SSL_CA")
MYSQL_SSL_CERT = _env("MYSQL_SSL_CERT")
MYSQL_SSL_KEY = _env("MYSQL_SSL_KEY")

# Write path (writes.py / actions.py): delegations, tickets, FMS raise and
# submit, leave, task transfer. 0 = read-only bot.
WRITES_ENABLED = _flag("WRITES_ENABLED", "1")
# The intrasite, for its support-ticket API (/api/support_ticket/create).
INTRASITE_URL = _env("INTRASITE_URL", "https://togetherwecan.alcoverealty.in").rstrip("/")
ST_API_KEY = _env("ST_API_KEY")
# A pending action waits this long for the asker's "yes".
CONFIRM_TTL_MIN = int(_env("CONFIRM_TTL_MIN", "30") or 30)

# ── Claude (conversation) ─────────────────────────────────────────────────
ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY")
CLAUDE_MODEL = _env("CLAUDE_MODEL", "claude-opus-5-5")
CLAUDE_EFFORT = _env("CLAUDE_EFFORT", "low")     # chat: fast replies
ANALYTICS_EFFORT = _env("ANALYTICS_EFFORT", "high")  # analysis / report questions: think it through
# "fast" = Claude fast mode (same model, up to ~2.5x faster output, DOUBLE price);
# off by default since the owner's $250 / month budget (23-Dec-2026). Even when
# on, it is used only while spend is within the month's pace (spend.py).
CLAUDE_SPEED = (_env("CLAUDE_SPEED", "standard") or "standard").strip().lower()
# Claude budget per calendar month (USD). Ahead of pace the bot thinks less; it
# never stops answering on cost alone. 0 = no budget steering.
MONTHLY_BUDGET_USD = float(_env("MONTHLY_BUDGET_USD", "250") or 0)

# ── OpenAI (voice notes only: speech-to-text and the spoken reply) ────────
OPENAI_API_KEY = _env("OPENAI_API_KEY")
OPENAI_TRANSCRIBE_MODEL = _env("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-transcribe")
OPENAI_TTS_MODEL = _env("OPENAI_TTS_MODEL", "gpt-4o-mini-tts")
OPENAI_TTS_VOICE = _env("OPENAI_TTS_VOICE", "alloy")
VOICE_REPLY = _flag("VOICE_REPLY", "1")          # answer a voice note with a voice note too

# ── Who the bot answers ───────────────────────────────────────────────────
# Full access: every employee and every data source, personal fields included.
# Owner, 01-Jan-2027: all data, view and edit, personal included, ONLY for
# Tathagata Sengupta, Santanu Bhattacharya, Swattik Chatterjee, Directors and EAs. Directors and EAs
# come from access.py (PC_DIRECTORS / PC_DIRECTOR_EAS); this list names the rest:
# AR002251 Tathagata Sengupta, AR000063 Santanu Bhattacharya, AR002252 Swattik
# Chatterjee. Everyone else: own
# data; an HOD also their team (access.py).
FULL_ACCESS_CODES = {c.strip().upper() for c in _env(
    "FULL_ACCESS_CODES", "AR002251,AR000063,AR002252").split(",") if c.strip()}
# PC tier (owner, 24-Dec-2026; 01-Jan-2027 adds Subrata Das AR000623, Sagar Das
# AR000773): all TWC, BWMS and HighRise ERP data and
# tasks, editable except HighRise (view only), but not other people's personal
# fields (their own are fine).
# Material market price from the internet (features/market_price.py): full access,
# Purchase / Procurement Dept by Employee_Master Department, plus these Emp Ids
# (owner, 01-Jan-2027: "map by Emp Id").
MARKET_PRICE_CODES = {c.strip().upper() for c in _env("MARKET_PRICE_CODES").split(",") if c.strip()}
PC_CODES = {c.strip().upper() for c in _env("PC_CODES", "AR001982,AR002219,AR000623,AR000773").split(",") if c.strip()}
# Phones (country code, digits only, comma-separated) with full access too.
ADMIN_PHONES = {p.strip().lstrip("+") for p in _env("ADMIN_PHONES").split(",") if p.strip()}
# The bot's owner(s): may pause the bot / switch jobs off from WhatsApp and get
# health alerts. Emp codes; the ADMIN_PHONES numbers count as owners too.
OWNER_CODES = {c.strip().upper() for c in _env("OWNER_CODES").split(",") if c.strip()}
# Only messages carrying this tag reach the bot (case-insensitive). Anything
# else on the number is the owner's own chat: not answered, not logged, never
# sent to an AI model. Empty = every message is considered (not recommended).
TRIGGER_TAG = _env("TRIGGER_TAG", "")   # owner, 03-Dec-2026: no tag; every message considered
# A voice note cannot carry a tag, so one is accepted only within this many
# minutes after the same person sent a tagged text. 0 = no voice notes.
VOICE_AFTER_TAG_MIN = int(_env("VOICE_AFTER_TAG_MIN", "5") or 0)
# For untagged traffic (TRIGGER_TAG empty) only: answer unknown numbers?
REPLY_TO_UNKNOWN = _flag("REPLY_TO_UNKNOWN", "0")
# Chat history as context (owner, 19-Dec-2026; chat_memory.py):
HISTORY_TURNS = int(_env("HISTORY_TURNS", "12"))            # recent exchanges sent with each question
HISTORY_MAX_AGE_MIN = int(_env("HISTORY_MAX_AGE_MIN", "2880"))   # ... from the last 2 days
# Kept for the chat_history look-back. 0 = for the bot's lifetime, never deleted
# (owner, 19-Dec-2026: "lifetime").
HISTORY_KEEP_DAYS = int(_env("HISTORY_KEEP_DAYS", "0") or 0)
CHAT_PROFILES = _flag("CHAT_PROFILES", "1")                 # running notes per person
PROFILE_EVERY = int(_env("PROFILE_EVERY", "8") or 8)        # rewrite the notes every N answers
# WhatsApp groups (owner, 11-Dec-2026: "Group tagging do"): the bot answers a
# group message only when tagged: an @mention of its number, or one of the
# GROUP_TAGS words. Untagged group traffic is never logged or sent to a model.
GROUPS_ENABLED = _flag("GROUPS_ENABLED", "1")
GROUP_TAGS = [t.strip().lower() for t in _env("GROUP_TAGS", "@ea,@assistant,@alcove,@bot").split(",") if t.strip()]
BOT_PHONE = re.sub(r"[^0-9]", "", _env("BOT_PHONE"))      # for @mentions; else read from the gateway
# Loop guard: another bot (e.g. an HR assistant on someone's number, 9-Dec-2026)
# can reply to our replies forever. Beyond LOOP_MAX_REPLIES answers to one
# number within LOOP_WINDOW_MIN, the bot goes quiet for that number.
LOOP_MAX_REPLIES = int(_env("LOOP_MAX_REPLIES", "12") or 0)
LOOP_WINDOW_MIN = int(_env("LOOP_WINDOW_MIN", "10") or 10)
# Numbers that are bots / auto-responders: never answered (digits, comma-separated).
IGNORE_PHONES = {p.strip().lstrip("+") for p in _env("IGNORE_PHONES").split(",") if p.strip()}

# ── Portal attachments (attachments.py): read-only S3 access per portal ────
# HRMS and Alcove Chat are not in the default list (KYC / pay documents and
# private chats); the owner turned them on for full access on 24-Dec-2026 in
# .env (ATTACH_PORTALS). Others only ever get files of their own tasks.
ATTACH_PORTALS = [p.strip().lower() for p in _env(
    "ATTACH_PORTALS", "intrasite,milaap,construction_erp,document_control,exec").split(",") if p.strip()]
PORTALS = {}
for _p in ATTACH_PORTALS:
    _u = _p.upper()
    if _env(f"{_u}_S3_BUCKET"):
        PORTALS[_p] = {"bucket": _env(f"{_u}_S3_BUCKET"), "prefix": _env(f"{_u}_S3_PREFIX"),
                       "region": _env(f"{_u}_AWS_REGION"),
                       "key_id": _env(f"{_u}_AWS_ACCESS_KEY_ID"),
                       "secret": _env(f"{_u}_AWS_SECRET_ACCESS_KEY")}

# ── Web app ───────────────────────────────────────────────────────────────
# Path prefix when served under the Employee Deploy Platform
# (https://employees.alcoverealty.in/p/<slug>/). The platform passes it as
# BASE_PATH and SCRIPT_NAME, while Caddy (handle_path) STRIPS it before the
# request reaches us. gunicorn reads SCRIPT_NAME from the environment on every
# request and refuses a path that doesn't start with it ("Request path '/'
# does not start with SCRIPT_NAME"), so it is taken out of the environment
# here and handled by the app itself (app.PrefixMiddleware).
BASE_PATH = (_env("BASE_PATH") or _env("SCRIPT_NAME")).rstrip("/")
if BASE_PATH and not BASE_PATH.startswith("/"):
    BASE_PATH = "/" + BASE_PATH
os.environ.pop("SCRIPT_NAME", None)

SECRET_KEY = _env("SECRET_KEY")
ADMIN_PASSWORD = _env("ADMIN_PASSWORD")
PUBLIC_BASE_URL = _env("PUBLIC_BASE_URL", "http://localhost:8095").rstrip("/")
PORT = int(_env("PORT", "8095"))
COOKIE_SECURE = _flag("COOKIE_SECURE", "0")
# DATA_DIR is the platform's persistent folder (when persistent storage is on):
# the MCP token, the event cursor and the message log must survive redeploys.
DB_PATH = Path(_env("DB_PATH") or (Path(_env("DATA_DIR")) / "assistant.db" if _env("DATA_DIR")
                                    else BASE_DIR / "state" / "assistant.db"))
TIMEZONE = _env("TIMEZONE", "Asia/Kolkata")


def problems() -> list:
    """Missing settings, for the dashboard and `python cli.py check`."""
    out = []
    if not WA_PHONE_ID:
        out.append("WA_PHONE_ID is not set.")
    if not WA_TOKEN:
        out.append("WA_TOKEN is empty: create an API key for this phone in the gateway portal "
                   "(permissions messages:read, messages:send, media:read).")
    if not ANTHROPIC_API_KEY:
        out.append("ANTHROPIC_API_KEY is not set: the bot cannot understand questions.")
    if not OPENAI_API_KEY:
        out.append("OPENAI_API_KEY is not set: voice notes cannot be transcribed (text still works).")
    if not SECRET_KEY:
        out.append("SECRET_KEY is not set: MCP tokens cannot be encrypted at rest.")
    if not ADMIN_PASSWORD:
        out.append("ADMIN_PASSWORD is not set: the dashboard is locked.")
    if WA_INBOUND_MODE == "webhook" and not WA_WEBHOOK_SECRET:
        out.append("WA_INBOUND_MODE=webhook but WA_WEBHOOK_SECRET is empty.")
    return out

# Scheduled feature sends (features.Job via scheduler.py). 0 = off.
JOBS_ENABLED = (_env("JOBS_ENABLED", "1") or "1").strip().lower() in ("1", "true", "yes", "on")
