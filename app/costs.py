"""What the Claude API calls cost. Every call made through clients.claude is priced from its token
counts and web searches and added to costs.json, so the scorecard can show returns after AI costs.

Prices are USD per million tokens (Anthropic's price list, Dec 2026). If they change, set
AI_PRICES in .env, e.g. AI_PRICES=opus:4/20,sonnet:2/10,haiku:0.1/0.5
"""
import datetime as dt
import json
import logging
import os
import contextlib
import contextvars
import threading

from zoneinfo import ZoneInfo

from . import config

ET = ZoneInfo("America/New_York")

log = logging.getLogger("costs")
_lock = threading.Lock()
DEFAULT_PRICES = {"opus": (4.0, 20.0), "sonnet": (2.0, 10.0), "haiku": (0.10, 0.50),
                  "fable": (8.0, 40.0), "mythos": (8.0, 40.0)}
CACHE_READ = 0.05            # cache hits cost 5% of the input price on Opus/Sonnet 5.5
CACHE_WRITE = 1.25           # 5-minute cache writes cost 125%
SEARCH_EACH = 0.01           # $10 per 1,000 web searches


def _prices():
    out = dict(DEFAULT_PRICES)
    for part in (os.environ.get("AI_PRICES") or "").split(","):
        try:
            name, pr = part.split(":")
            i, o = pr.split("/")
            out[name.strip().lower()] = (float(i), float(o))
        except ValueError:
            continue
    return out


def price_of(model, usage):
    """Dollar cost of one call from its usage block."""
    model = (model or "").lower()
    prices = _prices()
    inp, out = next((v for k, v in prices.items() if k in model), prices["sonnet"])
    u = usage or {}
    tokens = (u.get("input_tokens", 0) * inp + u.get("output_tokens", 0) * out
              + u.get("cache_creation_input_tokens", 0) * inp * CACHE_WRITE
              + u.get("cache_read_input_tokens", 0) * inp * CACHE_READ) / 1e6
    searches = ((u.get("server_tool_use") or {}).get("web_search_requests") or 0) * SEARCH_EACH
    return tokens + searches


_JOB = contextvars.ContextVar("ai_job", default="other")
JOB_NAMES = {"top10": "Top 10 write-ups", "plan_review": "Morning Buy plan review",
             "position_review": "Position review", "swaps": "Holdings comparison", "other": "Other"}


@contextlib.contextmanager
def job(name):
    """Tag every Claude call made inside this block with a job name, for the per-job cost line."""
    tok = _JOB.set(name)
    try:
        yield
    finally:
        _JOB.reset(tok)


def _path():
    return os.path.join(config.DATA_DIR, "costs.json")


def load():
    try:
        with open(_path()) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def add(model, usage, today=None):
    """Record one call. Never raises: cost tracking must not break a review."""
    try:
        cost = price_of(model, usage)
        day = (today or dt.datetime.now(ET).date()).isoformat()
        with _lock:
            d = load()
            d.setdefault("since", day)
            days = d.setdefault("days", {})
            days[day] = round(days.get(day, 0) + cost, 6)
            jm = d.setdefault("jobs", {}).setdefault(day[:7], {})
            jname = _JOB.get()
            jm[jname] = round(jm.get(jname, 0) + cost, 6)
            d["calls"] = d.get("calls", 0) + 1
            tmp = _path() + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(d, fh)
            os.replace(tmp, _path())
        return cost
    except Exception as e:
        log.warning("cost tracking: %s", e)
        return 0.0


def summary(start=None, today=None, d=None):
    """Totals for the scorecard. start = scorecard start date (YYYY-MM-DD). AI_COST_BEFORE in .env
    adds spend from before tracking began (from the Anthropic Console), so the net return is complete."""
    d = load() if d is None else d
    today = today or dt.datetime.now(ET).date()
    days = d.get("days") or {}
    month = today.strftime("%Y-%m")
    tracked = sum(v for k, v in days.items() if not start or k >= start)
    before = config.AI_COST_BEFORE
    since = d.get("since")
    recent = sorted(days)[-10:]               # the last 10 days with any AI use: tracks today's setup
    per_day = sum(days[k] for k in recent) / len(recent) if recent else 0.0
    return {"since": since, "calls": d.get("calls", 0),
            "today": round(days.get(today.isoformat(), 0), 4),
            "month": round(sum(v for k, v in days.items() if k.startswith(month)), 4),
            "tracked": round(tracked, 4), "before": before,
            "total": round(tracked + before, 4),
            "per_month_est": round(per_day * 21, 2),       # about 21 market days a month
            "jobs": {JOB_NAMES.get(k, k): round(v, 4) for k, v in
                     sorted(((d.get("jobs") or {}).get(month) or {}).items(), key=lambda kv: -kv[1])},
            "budget": config.AI_BUDGET_MONTH,
            "budget_used": round(month_spend(today), 2),
            "complete": bool(before) or not start or (since or "9999") <= start}


def month_spend(today=None):
    today = today or dt.datetime.now(ET).date()
    month = today.strftime("%Y-%m")
    start = max(month + "-01", config.AI_BUDGET_FROM or "")
    return sum(v for k, v in (load().get("days") or {}).items() if k.startswith(month) and k >= start)


def over_budget(today=None):
    """True once this month's AI spend reaches AI_BUDGET_MONTH (0 = no cap)."""
    b = config.AI_BUDGET_MONTH
    return bool(b) and month_spend(today) >= b
