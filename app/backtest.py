"""Backtest of the stock screen (the math stage, before any AI).

Every week for the last N years it ranks the stocks exactly the way the live screen does, using
only data available on that day, takes the top 10 (max 3 per industry) and measures what happened
over the next month. Compares against SPY, the average eligible stock and other rank buckets, and
also simulates the actual trade plan (buy zone / ATR stop / 2:1 target).

Run on the server:   docker compose exec app python -m app.backtest
Report:              https://<your site>/backtest

Known limits, stated in the report: only stocks that still trade today (survivorship bias, which
flatters results), today's market cap and industry are used for the filters, no earnings-date
penalty (no earnings history), no AI stage, no trading costs."""
import argparse
import datetime as dt
import html
import json
import logging
import math
import os
import pickle
import re
import sys
import time

import numpy as np

from . import config, scoring

log = logging.getLogger("backtest")
OUT_DIR = os.path.join(config.DATA_DIR, "backtest")
HOLD = 21          # trading days held (about a month)
STEP = 5           # rebalance every 5 trading days (weekly)
TOP = 10


# ------------------------------------------------------------------ data
def load_universe():
    """Today's common stocks/REITs (Stock Scout's universe). No market-cap filter here: today's market
    cap would leak the future, so only point-in-time price and dollar-volume filters are used."""
    def j(name, default):
        try:
            with open(os.path.join(config.DATA_DIR, name)) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return default
    uni, prof = j("universe.json", {}), j("profiles.json", {})
    syms = sorted(uni)
    sectors = {s: (prof.get(s) or {}).get("sector") or "Unknown" for s in syms}
    return syms, sectors


_FUND_WORDS = re.compile(r"\b(ETF|ETN|FUND|TRUST UNITS?|WARRANTS?|RIGHTS?|UNITS?|ACQUISITION|PREFERRED|NOTES?|"
                         r"DEPOSITARY SHS|INDEX|BOND|PORTFOLIO|PROSHARES|ISHARES|DIREXION|SPDR)\b", re.I)


def delisted_symbols(alpaca, active):
    """Stocks that no longer trade (bankrupt, bought out, delisted), so the test is not limited to
    survivors. Main exchanges only; funds, SPACs, warrants, units and preferreds are dropped by name;
    symbols reused by a company trading today are skipped (their history would be mixed)."""
    from .clients import _get
    r = _get(f"{config.ALPACA_TRADING_URL}/v2/assets", params={"status": "inactive", "asset_class": "us_equity"},
             headers=alpaca.h, limiter=alpaca.limiter, timeout=180)
    r.raise_for_status()
    out = []
    for a in r.json():
        sym, name = a.get("symbol") or "", a.get("name") or ""
        if (a.get("exchange") in ("NYSE", "NASDAQ", "AMEX") and re.fullmatch(r"[A-Z]{1,5}", sym)
                and sym not in active and not _FUND_WORDS.search(name)):
            out.append(sym)
    return sorted(set(out))


def fetch_bars(alpaca, syms, years, progress=print):
    os.makedirs(OUT_DIR, exist_ok=True)
    cache = os.path.join(OUT_DIR, f"bars_{years}y_v3.pkl")
    if os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 20 * 3600:
        try:
            with open(cache, "rb") as fh:
                saved = pickle.load(fh)
        except Exception:
            saved = None                      # half-written by an interrupted run: download again
        if isinstance(saved, dict) and set(syms) <= set(saved.get("requested", ())):
            progress(f"Using cached price history ({len(saved['data'])} symbols).")
            return saved["data"]
    for old in os.listdir(OUT_DIR):
        if old.startswith("bars_") and old.endswith(".pkl"):
            os.remove(os.path.join(OUT_DIR, old))       # old cache formats
    end = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=16)
    start = end - dt.timedelta(days=int(years * 365) + 420)
    data, allsyms = {}, sorted(set(syms) | {"SPY"})
    for i in range(0, len(allsyms), 100):
        batch = allsyms[i:i + 100]
        for s, b in alpaca.daily_bars(batch, start, end).items():
            if len(b) < 140:
                continue
            c = np.array([x["c"] for x in b], float)
            v = np.array([x["v"] for x in b], float)
            if s != "SPY":
                # never eligible on any day (too cheap or too thinly traded): no need to keep it in memory
                adv = np.convolve(c * v, np.ones(20) / 20, mode="valid")
                if c.max() < config.MIN_PRICE or adv.max() < config.MIN_DOLLAR_VOLUME:
                    continue
            data[s] = {"d": np.array([dt.date.fromisoformat(x["t"][:10]).toordinal() for x in b], np.int32),
                       "c": c, "v": v, "h": np.array([x["h"] for x in b], float),
                       "l": np.array([x["l"] for x in b], float), "o": np.array([x["o"] for x in b], float)}
        progress(f"Downloaded price history: {min(i + 100, len(allsyms))}/{len(allsyms)} symbols")
    with open(cache + ".tmp", "wb") as fh:
        pickle.dump({"requested": allsyms, "data": data}, fh)
    os.replace(cache + ".tmp", cache)         # never leave a half-written cache behind
    return data


# ------------------------------------------------------------------ simulation
def simulate_plan(bars, i, plan):
    """Buy at the close of day i (inside the buy zone by construction), then walk forward up to HOLD
    days: stop or target, whichever is touched first (a day touching both counts as the stop);
    otherwise sell at the close of the last day. Returns the result in R."""
    entry, stop, target = bars["c"][i], plan["stop"], plan["target"]
    risk = entry - stop
    if risk <= 0:
        return None
    last = min(i + HOLD, len(bars["c"]) - 1)
    for k in range(i + 1, last + 1):
        o, h, lo = bars["o"][k], bars["h"][k], bars["l"][k]
        if lo <= stop:
            exit_px = min(o, stop)          # a gap down fills at the open, below the stop
            return (exit_px - entry) / risk, "stop"
        if target is not None and h >= target:
            exit_px = max(o, target)        # a gap up fills at the open, above the target
            return (exit_px - entry) / risk, "target"
    return (bars["c"][last] - entry) / risk, "time"


DYN_HOLD = 63          # live positions have no time limit; give the moving-stop rules up to ~3 months
DYN_RULES = [
    ("fixed", "Fixed stop and 2:1 target (no moves)", dict(be=None, trail=False, target=True)),
    ("live", "Old live rule: breakeven at +1R (intraday), trail after +1.5R, target", dict(be="intraday", trail=True, target=True)),
    ("be_close", "Breakeven only after a CLOSE above +1R, trail, target", dict(be="close", trail=True, target=True)),
    ("trail_only", "No breakeven; trail after +1.5R, target", dict(be=None, trail=True, target=True)),
    ("no_target", "Breakeven on close + trail, NO target (let winners run)", dict(be="close", trail=True, target=False)),
]
DYN_FOR = ("current", "mom_trend_cap7", "gap_drift_trend")


def simulate_dynamic(bars, i, stop, target, atr, be=None, trail=False, use_target=True, hold=DYN_HOLD):
    """Like the live exit manager: buy at the close of day i; each day check the stop (first) and the
    target; after the day, move the stop to breakeven (intraday high or close above +1R) and trail it
    2.5 average daily ranges under the highest high once +1.5R is reached. Stop moves apply from the
    next day. Returns (R, days held) or None."""
    entry = bars["c"][i]
    risk = entry - stop
    if risk <= 0:
        return None
    tgt = target if use_target else None
    hi = entry
    last = min(i + hold, len(bars["c"]) - 1)
    for k in range(i + 1, last + 1):
        o, h, lo, c = bars["o"][k], bars["h"][k], bars["l"][k], bars["c"][k]
        if lo <= stop:
            return (min(o, stop) - entry) / risk, k - i
        if tgt is not None and h >= tgt:
            return (max(o, tgt) - entry) / risk, k - i
        hi = max(hi, h)
        if be == "intraday" and hi >= entry + risk:
            stop = max(stop, entry)
        elif be == "close" and c >= entry + risk:
            stop = max(stop, entry)
        if trail and atr and hi >= entry + 1.5 * risk:
            stop = max(stop, hi - 2.5 * atr)
    return (bars["c"][last] - entry) / risk, last - i


# ------------------------------------------------------------------ entry styles (how we get in)
ENTRY_DAYS = 5         # a waiting order lasts up to 5 trading days, like the live pullback orders
ENTRIES = [
    ("close", "Buy at the close (no 1.8:1 rule)"),
    ("pullback", "Live rule: buy now only if 1.8:1, otherwise a pullback limit for 5 days"),
    ("breakout", "Buy-stop above the 20-day high (buy strength), good for 5 days"),
]
ENTRY_EXITS = [("target", "stop + target, trail after +1.5R"), ("run", "stop, trail after +1.5R, no target")]


def _walk(b, k0, entry, stop, target, atr, hold=DYN_HOLD):
    """Holding from day k0 (the fill day, already checked) like the live exit manager with
    breakeven off: stop first, then target; trail 2.5 average daily ranges under the highest
    high once +1.5R is reached. Returns R."""
    risk = entry - stop
    hi = entry
    last = min(k0 + hold, len(b["c"]) - 1)
    for k in range(k0 + 1, last + 1):
        o, h, lo = b["o"][k], b["h"][k], b["l"][k]
        if lo <= stop:
            return (min(o, stop) - entry) / risk
        if target is not None and h >= target:
            return (max(o, target) - entry) / risk
        hi = max(hi, h)
        if atr and hi >= entry + 1.5 * risk:
            stop = max(stop, hi - 2.5 * atr)
    return (b["c"][last] - entry) / risk


def _fill_day(b, k0, entry, stop, target, atr, use_target):
    """A fill during day k0: if that day's low also reached the stop, count it as stopped out
    (we can't know the order of the day's moves, so assume the worse one)."""
    if b["l"][k0] <= stop:
        return (stop - entry) / (entry - stop)
    if use_target and target is not None and b["c"][k0] >= target:
        return (target - entry) / (entry - stop)
    return _walk(b, k0, entry, stop, target if use_target else None, atr)


def simulate_entries(b, i, f):
    """One candidate seen at the close of day i, entered three ways. Returns
    {entry: {exit: R or None (no fill)}} plus the reward:risk at the close."""
    pl = scoring.levels(f)
    p, atr = b["c"][i], f.get("atr")
    stop, tgt = pl["stop"], pl["target"]
    if not atr or p <= stop:
        return None
    if p - stop < config.MIN_STOP_ATR * atr:                 # the live stop floor
        stop = p - config.MIN_STOP_ATR * atr
    out = {}
    last_try = min(i + ENTRY_DAYS, len(b["c"]) - 2)
    # 1. buy at the close
    out["close"] = {ek: _walk(b, i, p, stop, tgt if ek == "target" else None, atr) for ek, _ in ENTRY_EXITS}
    # 2. the live rule
    k = config.MIN_REWARD_RISK
    ok = (tgt + k * stop) / (1 + k)
    if (tgt - p) / (p - stop) >= k:
        out["pullback"] = dict(out["close"])
    elif not (stop < ok < p and ok > 0.85 * p):
        out["pullback"] = {ek: None for ek, _ in ENTRY_EXITS}
    else:
        res = {ek: None for ek, _ in ENTRY_EXITS}
        for d in range(i + 1, last_try + 1):
            if b["l"][d] <= ok:
                fill = min(b["o"][d], ok)
                if fill > stop:
                    res = {ek: _fill_day(b, d, fill, stop, tgt, atr, ek == "target") for ek, _ in ENTRY_EXITS}
                break
        out["pullback"] = res
    # 3. buy-stop just above the 20-day high; same dollar risk per share as the live plan, 2:1 target
    pivot = float(np.max(b["h"][max(0, i - 19):i + 1])) * 1.001
    risk = p - stop
    res = {ek: None for ek, _ in ENTRY_EXITS}
    for d in range(i + 1, last_try + 1):
        if b["h"][d] >= pivot:
            fill = max(b["o"][d], pivot)
            res = {ek: _fill_day(b, d, fill, fill - risk, fill + 2 * risk, atr, ek == "target")
                   for ek, _ in ENTRY_EXITS}
            break
    out["breakout"] = res
    out["rr_close"] = (tgt - p) / (p - stop)
    return out


# ------------------------------------------------------------------ versions to compare
def _uptrend(f):
    return bool(f["sma200"] and f["sma50"] and f["price"] > f["sma200"] and f["sma50"] > f["sma200"])


def _no_pen(r):
    return sum(v for k, v in r["parts"].items() if k != "penalty")


GAP_MIN, GAP_VOL_X, GAP_WINDOW = 0.04, 3.0, 20


def gap_events(b):
    """Earnings-style gaps (proxy for post-earnings drift; old earnings dates aren't free):
    opened >= 4% above the prior close on >= 3x the prior 20-day average volume, and closed in the
    upper half of that day's range (buyers held the gap). Returns (last_event_index, gap_size,
    gap_low) arrays: for each day, the most recent such day at or before it (-1 if none)."""
    c, o, h, l, v = b["c"], b["o"], b["h"], b["l"], b["v"]
    n = len(c)
    last = np.full(n, -1, np.int32)
    size = np.zeros(n)
    low = np.zeros(n)
    if n < 22:
        return last, size, low
    avgv = np.convolve(v, np.ones(20) / 20, mode="full")[:n]       # mean of v[j-19..j]
    prev_avg = np.concatenate([[np.inf], avgv[:-1]])                # average BEFORE day j
    prev_avg[:20] = np.inf
    gap = np.concatenate([[0.0], o[1:] / c[:-1] - 1])
    upper = c >= l + 0.5 * (h - l)
    ev = (gap >= GAP_MIN) & (v >= GAP_VOL_X * prev_avg) & upper
    cur = -1
    for j in range(n):
        if ev[j]:
            cur = j
        last[j] = cur
    size[ev] = gap[ev]
    low[ev] = l[ev]
    return last, size, low


def _gap(r):
    g = r.get("gap")
    return g is not None and g["held"]


# key: (label, filter or None, sort key). All use the live 3-per-industry cap. Rows arrive scored.
VARIANTS = [
    ("current", "Current score (live today)", None, lambda r: r["score"]),
    ("no_penalty", "Current score without the penalties", None, _no_pen),
    ("mom", "Momentum only", None, lambda r: r["f"]["mom"]),
    ("mom_trend", "Momentum, uptrends only", lambda r: _uptrend(r["f"]), lambda r: r["f"]["mom"]),
    ("mom_trend_calm", "Momentum, uptrends only, skip very volatile (ATR > 5%)",
     lambda r: _uptrend(r["f"]) and r["f"]["atr_pct"] <= 0.05, lambda r: r["f"]["mom"]),
    ("mom_trend_cap7", "Momentum, uptrends only, skip extreme (ATR > 7%)",
     lambda r: _uptrend(r["f"]) and r["f"]["atr_pct"] <= 0.07, lambda r: r["f"]["mom"]),
    ("no_penalty_trend", "Current score without penalties, uptrends only", lambda r: _uptrend(r["f"]), _no_pen),
    ("mom_risk_adj", "Momentum ÷ volatility, uptrends only", lambda r: _uptrend(r["f"]),
     lambda r: r["f"]["mom"] / max(r["f"]["atr_pct"], 0.005)),
    ("near_high", "Closest to 52-week high, uptrends only", lambda r: _uptrend(r["f"]),
     lambda r: (r["f"]["off_high"], r["f"]["mom"])),
    ("gap_drift", "Earnings-style gap in the last month (biggest gap first)", _gap,
     lambda r: r["gap"]["size"]),
    ("gap_drift_trend", "Earnings-style gap, uptrends only, skip extreme (ATR > 7%)",
     lambda r: _gap(r) and _uptrend(r["f"]) and r["f"]["atr_pct"] <= 0.07, lambda r: r["gap"]["size"]),
    ("gap_plus_score", "Current score, only stocks with an earnings-style gap", _gap, lambda r: r["score"]),
]


def _exit_plans(f):
    """Exit rules to compare. Returns {key: {stop, target}}; target None = hold to the month end."""
    p, atr, cur = f["price"], f["atr"], levels_cur(f)
    cur_risk = p - cur["stop"]
    return {
        "current": cur,
        "cur_3to1": {"stop": cur["stop"], "target": p + 3 * cur_risk},
        "wide_2to1": {"stop": max(p - 3 * atr, p * 0.75), "target": p + 2 * min(3 * atr, p * 0.25)},
        "wide_hold": {"stop": max(p - 3 * atr, p * 0.75), "target": None},
    }


EXITS = [("current", "Current: ATR stop, 2:1 target"), ("cur_3to1", "Same stop, 3:1 target"),
         ("wide_2to1", "Wider 3×ATR stop, 2:1 target"), ("wide_hold", "Wider 3×ATR stop, no target (hold the month)")]


def levels_cur(f):
    return scoring.levels(f)


def run(data, sectors, years, progress=print):
    spy = data["SPY"]
    dates = spy["d"]
    first = max(260, len(dates) - int(years * 252) - HOLD)
    rebal = list(range(first, len(dates) - HOLD, STEP))
    syms = [s for s in data if s != "SPY"]

    def locate(s, day):
        d = data[s]["d"]
        k = int(np.searchsorted(d, day))
        return k if k < len(d) and d[k] == day else None
    # a stock whose prices stop well before today has stopped trading: count it at its last price
    # instead of dropping it (dropping it is exactly the survivorship bias)
    cutoff = dates[-6]
    ended = {s for s in syms if data[s]["d"][-1] < cutoff}
    gaps = {s: gap_events(data[s]) for s in syms}
    periods = []
    t0 = time.time()
    for n, ri in enumerate(rebal):
        day = dates[ri]
        spy_hist = {k: spy[k][:ri + 1] for k in ("c", "h", "l", "v")}
        spy_f = scoring.features(spy_hist, None, 1.0)
        rows = []
        for s in syms:
            k = locate(s, day)
            n_b = len(data[s]["c"])
            if k is None or k < 130 or k >= n_b - 1 or (k + HOLD >= n_b and s not in ended):
                continue
            b = data[s]
            h = {"c": b["c"][:k + 1], "h": b["h"][:k + 1], "l": b["l"][:k + 1], "v": b["v"][:k + 1]}
            try:
                f = scoring.features(h, None, 1.0, spy_f)
            except Exception:
                continue
            if not f or f["price"] < config.MIN_PRICE or f["adv20"] < config.MIN_DOLLAR_VOLUME:
                continue
            fwd = b["c"][min(k + HOLD, n_b - 1)] / b["c"][k] - 1
            ge = gaps[s]
            j = int(ge[0][k])
            gap = None
            if j >= 0 and k - j <= GAP_WINDOW:
                # "held": still above the gap day's low (the gap hasn't been filled/failed)
                gap = {"size": float(ge[1][j]), "days": k - j, "held": bool(b["c"][k] >= ge[2][j])}
            rows.append({"symbol": s, "sector": sectors.get(s) or s, "f": f, "k": k, "fwd": fwd,
                         "ended": s in ended, "gap": gap})
        if len(rows) < 50:
            continue
        scoring.score(rows, frozenset())
        top = scoring.pick_with_sector_cap(rows, TOP)
        plans = []
        for r in top:
            pl = scoring.levels(r["f"])
            res = simulate_plan(data[r["symbol"]], r["k"], pl)
            if res:
                plans.append({"r": res[0], "how": res[1]})
        entries = []
        for r in top:
            e = simulate_entries(data[r["symbol"]], r["k"], r["f"])
            if e:
                entries.append(e)
        by_mom = sorted(rows, key=lambda r: r["f"]["mom"] or -9, reverse=True)[:TOP]
        variants = {}
        for key, _label, flt, sk in VARIANTS:
            cand = [r for r in rows if flt is None or flt(r)]
            cand.sort(key=sk, reverse=True)
            picks = scoring.pick_with_sector_cap(cand, TOP)
            if len(picks) < 5:
                variants[key] = None          # not enough stocks passed (e.g. a bear market): sits in cash
                continue
            ex = {}
            for r in picks:
                for ek, pl in _exit_plans(r["f"]).items():
                    res = simulate_plan(data[r["symbol"]], r["k"], pl)
                    if res:
                        ex.setdefault(ek, []).append(
                            {"r": res[0], "ret": res[0] * (r["f"]["price"] - pl["stop"]) / r["f"]["price"]})
            variants[key] = {"ret": float(np.mean([r["fwd"] for r in picks])),
                             "ended": sum(1 for r in picks if r["ended"]),
                             "atr": float(np.mean([r["f"]["atr_pct"] for r in picks])),
                             "exits": {ek: {"r": float(np.mean([t["r"] for t in v])),
                                            "ret": float(np.mean([t["ret"] for t in v])),
                                            "win": sum(1 for t in v if t["r"] > 0) / len(v), "n": len(v)}
                                       for ek, v in ex.items()}}
            if key in DYN_FOR:
                dyn = {}
                for r in picks:
                    pl = levels_cur(r["f"])
                    for dk, _lbl, o in DYN_RULES:
                        res = simulate_dynamic(data[r["symbol"]], r["k"], pl["stop"], pl["target"], r["f"].get("atr"),
                                               be=o["be"], trail=o["trail"], use_target=o["target"])
                        if res:
                            d = dyn.setdefault(dk, {"n": 0, "r": 0.0, "win": 0, "scratch": 0, "days": 0, "big": 0})
                            d["n"] += 1
                            d["r"] += res[0]
                            d["win"] += res[0] > 0.05
                            d["scratch"] += abs(res[0]) <= 0.05
                            d["big"] += res[0] >= 3
                            d["days"] += res[1]
                variants[key]["dyn"] = dyn
        spy_fwd = spy["c"][ri + HOLD] / spy["c"][ri] - 1
        periods.append({
            "date": dt.date.fromordinal(int(day)).isoformat(), "n_eligible": len(rows), "n_ended": sum(1 for r in rows if r["ended"]),
            "top10": float(np.mean([r["fwd"] for r in top])),
            "rank11_50": float(np.mean([r["fwd"] for r in rows[10:50]])),
            "rank51_200": float(np.mean([r["fwd"] for r in rows[50:200]])) if len(rows) > 60 else None,
            "bottom_half": float(np.mean([r["fwd"] for r in rows[len(rows) // 2:]])),
            "universe": float(np.mean([r["fwd"] for r in rows])),
            "momentum_only": float(np.mean([r["fwd"] for r in by_mom])),
            "spy": float(spy_fwd), "regime": (scoring.regime(spy_f) or {}).get("level"),
            "plan_trades": plans, "entries": entries, "top_symbols": [r["symbol"] for r in top], "variants": variants})
        if n % 10 == 0:
            progress(f"Simulated {n + 1}/{len(rebal)} weeks ({time.time() - t0:.0f}s)")
    if periods:
        periods[0]["delisted_total"] = len(ended)
    return periods


# ------------------------------------------------------------------ summary
def _compound(rets):
    v, peak, dd = 1.0, 1.0, 0.0
    for r in rets:
        v *= 1 + r
        peak = max(peak, v)
        dd = min(dd, v / peak - 1)
    return v - 1, dd


def summarize(periods, years):
    if not periods:
        return {"error": "not enough history to test"}
    P = periods

    def avg(key):
        vals = [p[key] for p in P if p[key] is not None]
        return float(np.mean(vals)) if vals else None
    beat = sum(1 for p in P if p["top10"] > p["spy"]) / len(P)
    # non-overlapping months (every 4th weekly period) for compounding
    monthly = P[::4]
    top_c, top_dd = _compound([p["top10"] for p in monthly])
    spy_c, spy_dd = _compound([p["spy"] for p in monthly])
    uni_c, _ = _compound([p["universe"] for p in monthly])
    trades = [t for p in P for t in p["plan_trades"]]
    rs = [t["r"] for t in trades]
    regimes = {}
    for lvl in ("uptrend", "caution", "downtrend"):
        sub = [p for p in P if p["regime"] == lvl]
        if sub:
            regimes[lvl] = {"weeks": len(sub), "top10": float(np.mean([p["top10"] for p in sub])),
                            "spy": float(np.mean([p["spy"] for p in sub])),
                            "beat": sum(1 for p in sub if p["top10"] > p["spy"]) / len(sub),
                            "plan_avg_r": float(np.mean([t["r"] for p in sub for t in p["plan_trades"]]))
                            if any(p["plan_trades"] for p in sub) else None}
    variants = summarize_variants(P)
    return {
        "variants": variants, "best": pick_best(variants), "dynamic": summarize_dynamic(P), "entries": summarize_entries(P),
        "years": years, "weeks": len(P), "from": P[0]["date"], "to": P[-1]["date"],
        "avg_eligible": int(np.mean([p["n_eligible"] for p in P])),
        "delisted_total": P[0].get("delisted_total", 0),
        "delisted_avg_eligible": int(np.mean([p.get("n_ended", 0) for p in P])),
        "avg_month": {k: avg(k) for k in ("top10", "rank11_50", "rank51_200", "bottom_half", "universe",
                                          "momentum_only", "spy")},
        "beat_spy_pct": beat,
        "compound": {"top10": top_c, "spy": spy_c, "universe": uni_c, "top10_maxdd": top_dd, "spy_maxdd": spy_dd},
        "plan": {"trades": len(trades), "avg_r": float(np.mean(rs)) if rs else None,
                 "win_rate": sum(1 for r in rs if r > 0) / len(rs) if rs else None,
                 "stops": sum(1 for t in trades if t["how"] == "stop"),
                 "targets": sum(1 for t in trades if t["how"] == "target"),
                 "timeouts": sum(1 for t in trades if t["how"] == "time")},
        "regimes": regimes,
        "verdict": verdict(avg("top10"), avg("spy"), avg("universe"), beat, float(np.mean(rs)) if rs else None,
                           avg("rank11_50"), avg("bottom_half"))}


def summarize_variants(P):
    half = len(P) // 2
    out = []
    for key, label, _f, _s in VARIANTS:
        def ret(p):
            v = (p.get("variants") or {}).get(key)
            return v["ret"] if v else 0.0          # sitting in cash when nothing qualifies
        rets = [ret(p) for p in P]
        excess = [ret(p) - p["spy"] for p in P]
        comp, dd = _compound([ret(p) for p in P[::4]])
        exits = {}
        for ek, _lbl in EXITS:
            vals = [p["variants"][key]["exits"][ek] for p in P
                    if (p.get("variants") or {}).get(key) and ek in p["variants"][key]["exits"]]
            n = sum(v["n"] for v in vals)
            if n:
                exits[ek] = {"r": sum(v["r"] * v["n"] for v in vals) / n,
                             "ret": sum(v["ret"] * v["n"] for v in vals) / n,
                             "win": sum(v["win"] * v["n"] for v in vals) / n, "n": n}
        held = [p["variants"][key] for p in P if (p.get("variants") or {}).get(key)]
        n_picks = sum(10 for _ in held) or 1
        out.append({"key": key, "label": label, "avg": float(np.mean(rets)),
                    "vs_spy": float(np.mean(excess)),
                    "beat": sum(1 for x in excess if x > 0) / len(P),
                    "half1": float(np.mean(excess[:half])), "half2": float(np.mean(excess[half:])),
                    "compound": comp, "maxdd": dd, "cash_weeks": len(P) - len(held),
                    "atr": float(np.mean([v["atr"] for v in held])) if held else None, "exits": exits,
                    "ended_pct": sum(v.get("ended", 0) for v in held) / n_picks})
    return out


def summarize_entries(P):
    """Per market condition (and all weeks): for each entry style and exit, how often the order
    filled and the average R per filled trade and per candidate (no fill = 0R, stayed in cash)."""
    out = {}
    for lvl in ("all", "uptrend", "caution", "downtrend"):
        sub = [p for p in P if lvl == "all" or p["regime"] == lvl]
        cands = [e for p in sub for e in p.get("entries") or []]
        if not cands:
            continue
        row = {"weeks": len(sub), "cands": len(cands),
               "rr_close": float(np.median([e["rr_close"] for e in cands]))}
        for ek, _ in ENTRIES:
            for xk, _ in ENTRY_EXITS:
                rs = [e[ek][xk] for e in cands if e[ek][xk] is not None]
                row[f"{ek}/{xk}"] = {"fills": len(rs), "fill": len(rs) / len(cands),
                                     "avg_r": float(np.mean(rs)) if rs else None,
                                     "per_cand": float(np.sum(rs)) / len(cands),
                                     "win": sum(1 for x in rs if x > 0) / len(rs) if rs else None}
        out[lvl] = row
    return out


def entries_html(s):
    E = s.get("entries") or {}
    if not E:
        return ""
    def r(x):
        return "–" if x is None else f"{x:+.2f}R"
    blocks = ""
    names = {"all": "All weeks", "uptrend": "Market uptrend", "caution": "Market caution (like now)",
             "downtrend": "Market downtrend"}
    for lvl, row in E.items():
        trs = ""
        for ek, el in ENTRIES:
            for xk, xl in ENTRY_EXITS:
                c = row[f"{ek}/{xk}"]
                win = "–" if c["win"] is None else f"{c['win'] * 100:.0f}%"
                trs += (f"<tr><td>{html.escape(el)}<br><span class=m>{html.escape(xl)}</span></td>"
                        f"<td>{c['fill'] * 100:.0f}%</td><td><b>{r(c['avg_r'])}</b></td>"
                        f"<td>{win}</td>"
                        f"<td>{r(c['per_cand'])}</td></tr>")
        blocks += (f"<h3>{names[lvl]} · {row['weeks']} weeks · {row['cands']} candidates · median reward:risk "
                   f"at the close {row['rr_close']:.1f}:1</h3><table><tr><th>Entry / exit</th><th>Filled</th>"
                   f"<th>Avg per trade</th><th>Wins</th><th>Avg per candidate</th></tr>{trs}</table>")
    return ("<h2>How to get in: pullback limit vs buying strength</h2><p class=m>The screen's top 10 each week, "
            "entered three ways. Exits copy the live exit manager (breakeven off, trail 2.5 average daily ranges "
            "after +1.5R, up to 3 months). A fill on a day that also touched the stop counts as a loss. "
            "<b>Avg per trade</b> is what each filled trade earned; <b>avg per candidate</b> counts unfilled "
            "orders as 0R (stayed in cash), so it shows the total payoff of the approach.</p>" + blocks)


def summarize_dynamic(P):
    out = {}
    for key in DYN_FOR:
        agg = {}
        for p in P:
            v = (p.get("variants") or {}).get(key)
            for dk, d in ((v or {}).get("dyn") or {}).items():
                a = agg.setdefault(dk, {"n": 0, "r": 0.0, "win": 0, "scratch": 0, "days": 0, "big": 0})
                for f in a:
                    a[f] += d[f]
        out[key] = {dk: {"n": a["n"], "avg_r": a["r"] / a["n"], "win": a["win"] / a["n"],
                         "scratch": a["scratch"] / a["n"], "big": a["big"] / a["n"], "days": a["days"] / a["n"]}
                    for dk, a in agg.items() if a["n"]}
    return out


def pick_best(variants):
    """Best = highest average edge over the S&P 500 among versions that beat it in BOTH halves of the
    period and did not fall much further than the S&P at their worst. None if nothing qualifies."""
    ok = [v for v in variants if v["half1"] > 0 and v["half2"] > 0]
    if not ok:
        return None
    best = max(ok, key=lambda v: v["vs_spy"] / max(abs(v["maxdd"]), 0.05))
    ex = max(best["exits"].items(), key=lambda kv: kv[1]["r"]) if best["exits"] else (None, None)
    return {"key": best["key"], "label": best["label"], "exit": ex[0]}


def verdict(top, spy, uni, beat, plan_r, mid, bottom):
    lines = []
    edge = (top or 0) - (spy or 0)
    if edge > 0.005 and beat > 0.55:
        lines.append(f"The screen's top 10 beat the S&P 500 by {edge * 100:.1f} percentage points a month on average "
                     f"and won in {beat * 100:.0f}% of weeks: evidence the screen adds value.")
    elif edge > 0:
        lines.append(f"The top 10 beat the S&P 500 by a small margin ({edge * 100:.1f} pts a month, {beat * 100:.0f}% of "
                     f"weeks): weak evidence; could be luck or the survivorship bias.")
    else:
        lines.append(f"The top 10 did NOT beat the S&P 500 ({edge * 100:+.1f} pts a month): the screen's ranking is not "
                     f"showing an edge in this period. Worth changing before trusting it with real money.")
    if top is not None and mid is not None and bottom is not None:
        if top > mid > bottom:
            lines.append("Higher-ranked stocks did better than lower-ranked ones (top 10 > ranks 11-50 > bottom half): "
                         "the score is ranking in the right direction.")
        else:
            lines.append("The ranking is not consistently ordered (top 10 vs ranks 11-50 vs bottom half), which suggests "
                         "the score's weights could be improved.")
    if plan_r is not None:
        lines.append(f"Trading the plan (buy, ATR stop, 2:1 target, up to a month) averaged {plan_r:+.2f}R per trade "
                     + ("which is profitable before costs." if plan_r > 0.05 else "which is roughly break-even or worse."))
    return lines


# ------------------------------------------------------------------ report
def dynamic_html(s):
    D = s.get("dynamic") or {}
    if not any(D.values()):
        return ""
    labels = {k: l for k, l, *_ in VARIANTS}
    blocks = ""
    for key, rules in D.items():
        if not rules:
            continue
        best = max(rules, key=lambda dk: rules[dk]["avg_r"])
        rows = "".join(
            f"<tr{' style=\"background:#eaf6ee\"' if dk == best else ''}><td>{html.escape(lbl)}</td>"
            f"<td>{rules[dk]['avg_r']:+.2f}R</td><td>{rules[dk]['win'] * 100:.0f}%</td>"
            f"<td>{rules[dk]['scratch'] * 100:.0f}%</td><td>{rules[dk]['big'] * 100:.1f}%</td>"
            f"<td>{rules[dk]['days']:.0f}</td><td>{rules[dk]['n']}</td></tr>"
            for dk, lbl, _o in DYN_RULES if dk in rules)
        blocks += f"""<h3 style="margin:14px 0 4px">Picks from: {html.escape(labels.get(key, key))}</h3>
<table><tr><th>Exit rule</th><th>Avg result</th><th>Wins</th><th>Break-even exits</th><th>Big wins (3R+)</th>
<th>Avg days held</th><th>Trades</th></tr>{rows}</table>"""
    return f"""<h2>Moving-stop rules (the live exit manager), held up to 3 months</h2>
<p class="m">The live system trails the stop 2.5 average daily ranges under the high after +1.5R (it no longer
jumps to breakeven at +1R, after this test showed that shook out winners). These tables replay those rules on the same picks. "Break-even exits" are trades
closed within ±0.05R, usually by a breakeven stop. The highlighted row has the best average result.</p>{blocks}"""


def variants_html(s):
    V = s.get("variants") or []
    if not V:
        return ""
    best = s.get("best")
    if best:
        exl = dict(EXITS).get(best["exit"], "")
        rec = (f"<b>Best version: {html.escape(best['label'])}</b>, with exits “{html.escape(exl)}”. It beat the "
               f"S&amp;P 500 in both halves of the period and has the best edge for the size of its worst drop.")
    else:
        rec = "<b>No version beat the S&amp;P 500 in both halves of the period.</b> None is clearly better than the index."
    def vol(x):
        return "–" if x is None else f"{x * 100:.1f}%"
    hl = ' style="background:#eaf6ee"'
    rows = "".join(
        f"<tr{hl if best and v['key'] == best['key'] else ''}><td>{html.escape(v['label'])}</td>"
        f"<td>{pct(v['avg'])}</td><td>{pct(v['vs_spy'])}</td><td>{v['beat'] * 100:.0f}%</td>"
        f"<td>{pct(v['half1'])} / {pct(v['half2'])}</td><td>{pct(v['compound'], 0)}</td><td>{pct(v['maxdd'], 0)}</td>"
        f"<td>{vol(v['atr'])}</td><td>{v.get('ended_pct', 0) * 100:.1f}%</td></tr>" for v in V)
    erows = ""
    for v in V:
        cells = "".join(
            (f"<td>{v['exits'][ek]['r']:+.2f}R · {pct(v['exits'][ek]['ret'])} · {v['exits'][ek]['win'] * 100:.0f}% win</td>"
             if ek in v["exits"] else "<td>–</td>") for ek, _ in EXITS)
        erows += f"<tr><td>{html.escape(v['label'])}</td>{cells}</tr>"
    ehead = "".join(f"<th>{html.escape(lbl)}</th>" for _, lbl in EXITS)
    return f"""<h2>Which version of the screen works best?</h2>
<div class="box">{rec}</div>
<p class="m">Every version picks 10 stocks a week (max 3 per industry) using only data known that day. “vs S&amp;P” is the
average monthly gain above the S&amp;P 500. The two halves check it was not luck in one stretch. Weeks where fewer than
5 stocks qualify count as cash (0%). “Volatility” is the picks' typical daily range: higher means bumpier.</p>
<table><tr><th>Version</th><th>Avg month</th><th>vs S&amp;P</th><th>Beat S&amp;P</th><th>vs S&amp;P: 1st / 2nd half</th>
<th>Growth of $1</th><th>Worst drop</th><th>Volatility</th><th>Picks that later stopped trading</th></tr>{rows}
<tr><td>S&amp;P 500 (SPY)</td><td>{pct(s['avg_month']['spy'])}</td><td>–</td><td>–</td><td>–</td>
<td>{pct(s['compound']['spy'], 0)}</td><td>{pct(s['compound']['spy_maxdd'], 0)}</td><td>–</td><td>–</td></tr></table>
{dynamic_html(s)}
<h2>Which exits work best?</h2>
<p class="m">Each version's picks traded with different stop/target rules, held at most a month. Each cell shows the
average result in R (what matters with 2%-risk sizing), the average % gain per trade, and the win rate.</p>
<div style="overflow-x:auto"><table><tr><th>Version</th>{ehead}</tr>{erows}</table></div>"""


def pct(x, d=1):
    return "–" if x is None else f"{x * 100:+.{d}f}%"


def report_html(s):
    if "error" in s:
        return f"<p>{html.escape(s['error'])}</p>"
    a, c, p = s["avg_month"], s["compound"], s["plan"]
    rows = "".join(f"<tr><td>{html.escape(k)}</td><td>{pct(v)}</td></tr>" for k, v in [
        ("Screen top 10 (what the system picks from)", a["top10"]), ("Ranks 11–50", a["rank11_50"]),
        ("Ranks 51–200", a["rank51_200"]), ("Bottom half of eligible stocks", a["bottom_half"]),
        ("Average eligible stock", a["universe"]), ("Momentum only top 10 (simpler alternative)", a["momentum_only"]),
        ("S&P 500 (SPY)", a["spy"])])
    def rfmt(x):
        return "–" if x is None else f"{x:+.2f}R"
    reg = "".join(f"<tr><td>{k}</td><td>{v['weeks']}</td><td>{pct(v['top10'])}</td><td>{pct(v['spy'])}</td>"
                  f"<td>{v['beat'] * 100:.0f}%</td><td>{rfmt(v['plan_avg_r'])}</td></tr>"
                  for k, v in s["regimes"].items())
    ver = "".join(f"<li>{html.escape(x)}</li>" for x in s["verdict"])
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stock Scout backtest</title><style>
body{{font:15px/1.5 -apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#16181d}}
table{{border-collapse:collapse;width:100%;margin:8px 0 18px}}td,th{{border-bottom:1px solid #e3e6eb;padding:7px 10px;text-align:right}}
td:first-child,th:first-child{{text-align:left}}th{{background:#eef1f6;font-size:13px}}.box{{background:#f6f7f9;border-radius:10px;padding:12px 16px}}
.m{{color:#646a76;font-size:13px}}</style></head><body>
<h1>Stock Scout: screen backtest</h1>
<p class="m">{s['weeks']} weekly picks from {s['from']} to {s['to']} · about {s['avg_eligible']} eligible stocks each week ·
each pick held {HOLD} trading days (about a month) · generated {dt.datetime.now().strftime('%b %d, %Y %I:%M %p')}</p>
<div class="box"><b>Verdict</b><ul>{ver}</ul></div>
{entries_html(s)}
{variants_html(s)}
<h2>Detail: the current score</h2>
<h2 style="font-size:17px">Average one-month return</h2><table><tr><th>Group</th><th>Avg per month</th></tr>{rows}</table>
<p>Top 10 beat the S&amp;P 500 in <b>{s['beat_spy_pct'] * 100:.0f}%</b> of weeks.</p>
<h2>Growth of $1 (non-overlapping months)</h2><table><tr><th></th><th>Total</th><th>Worst drop</th></tr>
<tr><td>Screen top 10</td><td>{pct(c['top10'])}</td><td>{pct(c['top10_maxdd'])}</td></tr>
<tr><td>S&amp;P 500</td><td>{pct(c['spy'])}</td><td>{pct(c['spy_maxdd'])}</td></tr>
<tr><td>Average eligible stock</td><td>{pct(c['universe'])}</td><td>–</td></tr></table>
<h2>Trading the plan (buy zone, ATR stop, 2:1 target)</h2>
<p>{p['trades']} simulated trades · average <b>{'–' if p['avg_r'] is None else f"{p['avg_r']:+.2f}R"}</b> per trade ·
win rate {'–' if p['win_rate'] is None else f"{p['win_rate'] * 100:.0f}%"} · stopped out {p['stops']} · hit target {p['targets']} · closed after a month {p['timeouts']}</p>
<h2>By market condition (the market check)</h2><table><tr><th>Market</th><th>Weeks</th><th>Top 10</th><th>S&amp;P 500</th><th>Top 10 won</th><th>Plan avg</th></tr>{reg}</table>
<h2>Limits of this test</h2><ul class="m">
<li>Includes {s.get('delisted_total', 0)} stocks that have since stopped trading (bankrupt, bought out or delisted; about
{s.get('delisted_avg_eligible', 0)} of them eligible in a typical week), counted at their last trading price. Some
bankrupt stocks keep falling after leaving the exchange, so those losses may be a little understated.</li>
<li>Eligibility uses only what was known that day (price at least ${config.MIN_PRICE:g} and at least
${config.MIN_DOLLAR_VOLUME / 1e6:g}M traded per day); the live site's $1B market-cap minimum can't be applied historically.
Industry is today's (none for stocks that stopped trading).</li><li>No earnings-date penalty (no earnings history), and no AI stage: this tests the math screen only.</li>
<li>No trading costs or slippage; fills at the close (stops at the open if the price gaps through them).</li></ul>
</body></html>"""


def main(argv=None):
    ap = argparse.ArgumentParser(description="Backtest the Stock Scout screen")
    ap.add_argument("--years", type=float, default=3)
    ap.add_argument("--survivors-only", action="store_true", help="skip stocks that no longer trade")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    from .clients import Alpaca
    syms, sectors = load_universe()
    if not syms:
        print("No universe yet: let Stock Scout finish its first full load, then run this again.")
        return 1
    print(f"Backtesting {len(syms)} stocks over {args.years:g} years. First run downloads history (a few minutes)...")
    alpaca = Alpaca()
    gone = [] if args.survivors_only else delisted_symbols(alpaca, set(syms))
    print(f"Adding {len(gone)} stocks that no longer trade (to avoid testing survivors only).")
    data = fetch_bars(alpaca, syms + gone, args.years)
    print(f"Price history found for {sum(1 for s in gone if s in data)} of them.")
    periods = run(data, sectors, args.years)
    s = summarize(periods, args.years)
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "summary.json"), "w") as fh:
        json.dump(s, fh, indent=1, default=str)
    with open(os.path.join(OUT_DIR, "report.html"), "w") as fh:
        fh.write(report_html(s))
    print("\n".join(["", "RESULTS"] + s.get("verdict", [s.get("error", "")])))
    if "avg_month" in s:
        a = s["avg_month"]
        print(f"Avg month: top 10 {pct(a['top10'])} | S&P 500 {pct(a['spy'])} | avg stock {pct(a['universe'])}"
              f" | beat S&P in {s['beat_spy_pct'] * 100:.0f}% of weeks")
    for lvl, row in (s.get("entries") or {}).items():
        print(f"\nEntries, {lvl} ({row['weeks']} weeks, {row['cands']} candidates):")
        for ek, el in ENTRIES:
            for xk, _ in ENTRY_EXITS:
                c = row[f"{ek}/{xk}"]
                ar = "-" if c["avg_r"] is None else f"{c['avg_r']:+.2f}R"
                print(f"  {ek:9s} {xk:7s} filled {c['fill'] * 100:3.0f}%  per trade {ar:>7s}  per candidate {c['per_cand']:+.2f}R")
    print("Full report: https://" + (config.SITE_DOMAIN or "<your site>") + "/backtest")
    return 0


if __name__ == "__main__":
    sys.exit(main())
