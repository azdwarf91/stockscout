"""AI track record: every recommendation is logged and checked a month later against the S&P 500,
whether or not it was bought. This measures the AI's judgment directly (the backtest can't), with far
more examples than the account's own trades.

Kinds logged:
  buy_now  - morning plan review said BUY NOW (entry = price at the review)
  wait     - review said WAIT with a pullback price (entry only if the price later reached it in time)
  skip     - review said SKIP (tracked as if bought, to see whether skipping was right)
  ai_top10 - the AI's top 10 list
  screen   - the math screen's top 10 (the baseline the backtest measured)
Each call also saves the stock's numbers on that day ("features": RSI, returns, volatility, beta,
valuation, growth, analyst view, days to earnings, and for review calls the latest earnings surprise
and insider activity), so winners and losers can later be compared on what was known beforehand.
The same stock+kind is logged at most once a week, so repeated daily calls don't count as many wins.
"""
import datetime as dt
import json
import logging
import os
import threading

from . import config

log = logging.getLogger("tracker")
HOLD = 21                       # trading days, about a month (same as the backtest)
DEDUPE_DAYS = 7
KINDS = [("buy_now", "Claude said BUY NOW"), ("wait", "Claude said WAIT (filled at the pullback price)"),
         ("skip", "Claude said SKIP (as if bought anyway)"), ("ai_top10", "AI top 10 list"),
         ("screen", "Math screen top 10 (no AI)")]
_lock = threading.Lock()


def _path():
    return os.path.join(config.DATA_DIR, "recs.json")


def load():
    try:
        with open(_path()) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def save(recs):
    tmp = _path() + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(recs, fh)
    os.replace(tmp, _path())


def _num(x):
    try:
        x = float(x)
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


def record(entries, today=None, spy_price=None, regime=None):
    """entries: dicts with symbol, kind, price, and optionally stop, target, wait_limit, wait_until,
    conviction, headline. Returns how many were added."""
    today = today or dt.date.today()
    added = 0
    with _lock:
        recs = load()
        recent = {(r["symbol"], r["kind"]) for r in recs
                  if (today - dt.date.fromisoformat(r["date"])).days < DEDUPE_DAYS}
        for e in entries:
            sym, kind, price = e.get("symbol"), e.get("kind"), _num(e.get("price"))
            if not sym or kind not in dict(KINDS) or not price or (sym, kind) in recent:
                continue
            r = {"symbol": sym, "kind": kind, "date": today.isoformat(), "price": round(price, 4),
                 "spy": spy_price, "regime": regime, "conviction": e.get("conviction"),
                 "headline": (e.get("headline") or "")[:160], "stop": _num(e.get("stop")),
                 "target": _num(e.get("target")), "status": "open"}
            if e.get("features"):
                r["features"] = e["features"]
            if e.get("model"):
                r["model"] = e["model"]
            if kind == "wait":
                wl = _num(e.get("wait_limit"))
                if not wl:
                    continue                    # a wait about an event, not a price: nothing to measure
                r.update(wait_limit=wl, wait_until=e.get("wait_until") or
                         (today + dt.timedelta(days=7)).isoformat(), status="waiting")
            # the stop must be below the entry to measure R
            if r["stop"] and r["stop"] >= (r.get("wait_limit") or price):
                r["stop"] = None
            recs.append(r)
            recent.add((sym, kind))
            added += 1
        if added:
            save(recs)
    return added


def _simulate(bars, start, entry, stop, target):
    """Follow the plan from the day after entry for up to HOLD days. Returns (R, how) or (None, None)."""
    if not stop:
        return None, None
    risk = entry - stop
    end = min(start + HOLD, len(bars) - 1)
    for k in range(start + 1, end + 1):
        b = bars[k]
        if b["l"] <= stop:
            return (min(b["o"], stop) - entry) / risk, "stop"
        if target and b["h"] >= target:
            return (max(b["o"], target) - entry) / risk, "target"
    return (bars[end]["c"] - entry) / risk, "time"


def evaluate(recs, bars_by_sym, today=None):
    """Update recs in place from daily bars ({sym: [{t,o,h,l,c}]} with SPY included).
    A rec is final once HOLD trading days have passed since its entry."""
    today = today or dt.date.today()
    spy = bars_by_sym.get("SPY") or []
    spy_by_date = {b["t"][:10]: b["c"] for b in spy}
    spy_dates = sorted(spy_by_date)
    changed = 0
    for r in recs:
        if r["status"] in ("done", "expired"):
            continue
        bars = bars_by_sym.get(r["symbol"]) or []
        if r["status"] == "waiting":
            hit = next((k for k, b in enumerate(bars) if r["date"] <= b["t"][:10] <= r["wait_until"]
                        and b["l"] <= r["wait_limit"]), None)
            if hit is None:
                if today.isoformat() > r["wait_until"]:
                    r["status"] = "expired"         # never came down to the price: no trade
                    changed += 1
                continue
            b = bars[hit]
            r.update(status="open", entry_date=b["t"][:10], entry=round(min(b["o"], r["wait_limit"]), 4),
                     spy_entry=spy_by_date.get(b["t"][:10]))
            changed += 1
        if "entry" not in r:
            r["entry"], r["entry_date"] = r["price"], r["date"]
            if not r.get("spy_entry"):
                r["spy_entry"] = r.get("spy") or spy_by_date.get(r["date"])
        # index of the entry day in the stock's bars
        k0 = next((k for k, b in enumerate(bars) if b["t"][:10] >= r["entry_date"]), None)
        if k0 is None:
            continue
        held = len(bars) - 1 - k0
        last = bars[min(k0 + HOLD, len(bars) - 1)]
        r["ret"] = last["c"] / r["entry"] - 1
        spy_last = spy_by_date.get(last["t"][:10])
        if spy_last and r.get("spy_entry"):
            r["spy_ret"] = spy_last / r["spy_entry"] - 1
            r["vs_spy"] = r["ret"] - r["spy_ret"]
        r["days"] = min(held, HOLD)
        if held >= HOLD:
            rr, how = _simulate(bars, k0, r["entry"], r.get("stop"), r.get("target"))
            r.update(status="done", r_mult=rr, plan_exit=how, done_date=last["t"][:10])
        changed += 1
    return changed


def update(alpaca, now=None):
    """Download bars for unfinished recs and re-score them. Called once a day after the close."""
    with _lock:
        recs = load()
        live = [r for r in recs if r["status"] in ("open", "waiting")]
        if not live:
            return 0
        start = min(dt.date.fromisoformat(r["date"]) for r in live) - dt.timedelta(days=5)
        end = (now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(minutes=16)
        syms = sorted({r["symbol"] for r in live} | {"SPY"})
        bars = {}
        for i in range(0, len(syms), 100):
            bars.update(alpaca.daily_bars(syms[i:i + 100], dt.datetime.combine(start, dt.time(),
                                                                                 dt.timezone.utc), end))
        n = evaluate(recs, bars)
        save(recs)
    log.info("track record updated: %d recommendations re-scored", n)
    return n


def summary(recs=None):
    """Per kind: finished count, avg 1-month return, vs S&P, beat rate, plan R; plus open counts."""
    recs = load() if recs is None else recs
    out = []
    for kind, label in KINDS:
        rs = [r for r in recs if r["kind"] == kind]
        done = [r for r in rs if r["status"] == "done" and r.get("vs_spy") is not None]
        rr = [r["r_mult"] for r in done if r.get("r_mult") is not None]
        out.append({"kind": kind, "label": label, "total": len(rs), "done": len(done),
                    "open": sum(1 for r in rs if r["status"] == "open"),
                    "waiting": sum(1 for r in rs if r["status"] == "waiting"),
                    "expired": sum(1 for r in rs if r["status"] == "expired"),
                    "avg_ret": _mean([r["ret"] for r in done]), "avg_vs_spy": _mean([r["vs_spy"] for r in done]),
                    "beat": (sum(1 for r in done if r["vs_spy"] > 0) / len(done)) if done else None,
                    "avg_r": _mean(rr), "n_r": len(rr), **_so_far(rs)})
    first = min((r["date"] for r in recs), default=None)
    groups = breakdown(recs)
    recent = sorted((r for r in recs if r["kind"] in ("buy_now", "wait", "skip") and r["status"] != "expired"),
                    key=lambda r: r["date"], reverse=True)[:15]
    return {"since": first, "kinds": out, "hold_days": HOLD, "groups": groups,
            "recent": [{k: r.get(k) for k in ("symbol", "kind", "date", "entry", "price", "ret", "vs_spy",
                                                "status", "days", "r_mult", "headline")} for r in recent]}


def _so_far(rs):
    """Interim numbers for calls still running (scored each night up to today): an early look only,
    since most have run a few days of the month they're judged on."""
    run = [r for r in rs if r["status"] == "open" and r.get("vs_spy") is not None and (r.get("days") or 0) >= 1]
    return {"sf_n": len(run), "sf_vs_spy": _mean([r["vs_spy"] for r in run]),
            "sf_beat": (sum(1 for r in run if r["vs_spy"] > 0) / len(run)) if run else None,
            "sf_days": _mean([r["days"] for r in run])}


def _conv_band(c):
    try:
        c = int(c)
    except (TypeError, ValueError):
        return None
    return "high" if c >= 4 else "low" if c >= 2 else None


BREAKDOWN = [
    ("Claude's buy calls (BUY NOW + filled WAIT), conviction 4-5", ("buy_now", "wait"), "conv", "high"),
    ("Claude's buy calls (BUY NOW + filled WAIT), conviction 2-3", ("buy_now", "wait"), "conv", "low"),
    ("AI top 10, conviction 4-5", ("ai_top10",), "conv", "high"),
    ("AI top 10, conviction 2-3", ("ai_top10",), "conv", "low"),
    ("Claude's buy calls in a market uptrend", ("buy_now", "wait"), "regime", "uptrend"),
    ("Claude's buy calls in a market caution", ("buy_now", "wait"), "regime", "caution"),
    ("AI top 10 in a market uptrend", ("ai_top10",), "regime", "uptrend"),
    ("AI top 10 in a market caution", ("ai_top10",), "regime", "caution"),
    ("Claude's buy calls, Opus review (Dec)", ("buy_now", "wait"), "model", "opus"),
    ("Claude's buy calls, Sonnet review (from Jan)", ("buy_now", "wait"), "model", "sonnet"),
    ("Claude said SKIP, Opus review (Dec)", ("skip",), "model", "opus"),
    ("Claude said SKIP, Sonnet review (from Jan)", ("skip",), "model", "sonnet"),
]


def _model_band(r):
    m = r.get("model") or ("opus" if r["kind"] in ("buy_now", "wait", "skip") and r["date"] < "2027-01-01" else "")
    return "opus" if "opus" in m else "sonnet" if "sonnet" in m else None


def breakdown(recs):
    """The same scores split by conviction and by market condition, to answer questions like
    'should a 2-of-5 conviction stock be bought at all?' Rows with no calls are left out."""
    out = []
    for label, kinds, field, val in BREAKDOWN:
        rs = [r for r in recs if r["kind"] in kinds and r["status"] != "expired"
              and (_conv_band(r.get("conviction")) if field == "conv" else
                   _model_band(r) if field == "model" else r.get("regime")) == val]
        if not rs:
            continue
        done = [r for r in rs if r["status"] == "done" and r.get("vs_spy") is not None]
        rr = [r["r_mult"] for r in done if r.get("r_mult") is not None]
        out.append({"label": label, "total": len(rs), "done": len(done), "running": len(rs) - len(done),
                    "avg_ret": _mean([r["ret"] for r in done]), "avg_vs_spy": _mean([r["vs_spy"] for r in done]),
                    "beat": (sum(1 for r in done if r["vs_spy"] > 0) / len(done)) if done else None,
                    "avg_r": _mean(rr)})
    return out


def _mean(xs):
    return sum(xs) / len(xs) if xs else None
