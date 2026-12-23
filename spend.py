"""
Claude spend for the month, against MONTHLY_BUDGET_USD (owner, 23-Dec-2026:
"my bot claude budget will roughly be around 250 dollars per month").

Every Claude response is priced from its usage and added to this month's
total (Kolkata calendar month). The total steers the bot:

  ok     spend is within the month's pace: settings as configured
  tight  ahead of pace: chat at low effort, analysis at medium, no fast mode
  over   the month's budget is used up: low effort everywhere, no fast mode

The bot never stops answering on cost alone; it just thinks less.
"""

import calendar
import datetime as dt
import logging
import threading

import config
import store

log = logging.getLogger("spend")

# USD per million tokens: input, output, cache read. Cache writes cost 1.25x
# input (5-minute cache) or 2x input (1-hour cache). Fast mode doubles all.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
_DEFAULT = PRICES["claude-opus-5-5"]
_EFFORTS = ["low", "medium", "high", "xhigh", "max"]
CUSHION = 0.05            # early in the month: allow 5% of the budget before "tight"
_lock = threading.Lock()


def _now():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30)))


def _key(now=None):
    return "spend." + (now or _now()).strftime("%Y-%m")


def _get(u, name):
    v = getattr(u, name, None) if not isinstance(u, dict) else u.get(name)
    return v or 0


def cost(usage, model=None):
    """USD for one response's usage."""
    if usage is None:
        return 0.0
    p_in, p_out, p_read = PRICES.get(model or "", _DEFAULT)
    cc = _get(usage, "cache_creation")
    w5, w1h = (_get(cc, "ephemeral_5m_input_tokens"), _get(cc, "ephemeral_1h_input_tokens")) if cc else (0, 0)
    written = _get(usage, "cache_creation_input_tokens")
    if not (w5 or w1h):
        w5 = written                      # no breakdown: assume the 5-minute rate
    usd = (_get(usage, "input_tokens") * p_in + _get(usage, "output_tokens") * p_out
           + _get(usage, "cache_read_input_tokens") * p_read
           + w5 * p_in * 1.25 + w1h * p_in * 2.0) / 1e6
    if str(_get(usage, "speed")).lower() == "fast":
        usd *= 2
    return usd


def record(resp, model=None):
    """Adds one response to the month's total. Never raises."""
    try:
        usd = cost(getattr(resp, "usage", None), getattr(resp, "model", None) or model)
        if usd <= 0:
            return 0.0
        k = _key()
        with _lock:
            cur = store.get(k) or {"usd": 0.0, "calls": 0}
            cur = {"usd": round(cur.get("usd", 0.0) + usd, 6), "calls": cur.get("calls", 0) + 1}
            store.put(k, cur)
        return usd
    except Exception:  # noqa: BLE001 - accounting must never break an answer
        log.warning("could not record Claude spend", exc_info=True)
        return 0.0


def month(now=None):
    """{'usd', 'calls', 'budget', 'pace', 'state'} for the current month."""
    now = now or _now()
    cur = store.get(_key(now)) or {"usd": 0.0, "calls": 0}
    budget = float(config.MONTHLY_BUDGET_USD or 0)
    days = calendar.monthrange(now.year, now.month)[1]
    elapsed = (now.day - 1 + (now.hour * 3600 + now.minute * 60) / 86400) / days
    pace = budget * min(1.0, elapsed + CUSHION)
    usd = float(cur.get("usd", 0.0))
    if budget <= 0:
        state = "ok"
    elif usd >= budget:
        state = "over"
    elif usd > pace:
        state = "tight"
    else:
        state = "ok"
    return {"usd": round(usd, 2), "calls": cur.get("calls", 0), "budget": budget,
            "pace": round(pace, 2), "state": state}


def state():
    try:
        return month()["state"]
    except Exception:  # noqa: BLE001
        return "ok"


def effort(configured, analytic=False):
    """The effort to use now: the configured one, lowered when spend runs ahead."""
    s = state()
    if s == "over":
        cap = "low"
    elif s == "tight":
        cap = "medium" if analytic else "low"
    else:
        return configured
    if configured not in _EFFORTS:
        return cap
    return _EFFORTS[min(_EFFORTS.index(configured), _EFFORTS.index(cap))]


def fast_allowed():
    return state() == "ok"
