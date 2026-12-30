"""Can we learn what the "sensible winners" looked like beforehand, and would that have picked them?

A sensible winner: over the next 21 trading days it gains GOOD_MIN to GOOD_MAX, and its close never
falls more than MAX_DIP below the buy price (a normal stop would not have been hit).

Every week, for every eligible stock, it records 30 facts known that day (recent returns,
SMA/EMA trend, RSI, MACD, Bollinger, ATR, ADX, Stochastic, OBV, distance from highs, volume, market mood), each as a percentile rank against
the other stocks that day. Then:

  1. Profile: how winners differed from everything else, and whether each pattern held in both the
     older and the newer years (a pattern that flips is not a pattern).
  2. Walk-forward test: a simple model (logistic regression) learns only from earlier years, then
     picks the top 15 each month in the next year, which it has never seen. Repeated for each of
     the last 3 years. Compared with the base rate, random picks, SPY and the average stock.

Run on the server:   docker compose exec app python -m app.pattern_bt --years 6"""
import argparse
import json
import logging
import os
import sys
import warnings

import numpy as np

from . import config
from .momentum_bt import build, RANDOM_RUNS, COST

log = logging.getLogger("pattern_bt")
HOLD = 21
STEP = 5
GOOD_MIN, GOOD_MAX, MAX_DIP = 0.05, 0.25, 0.06
TOP = 15
TEST_YEARS = 3
GAP = 5            # samples (weeks) left out between training and test so their months don't overlap

FEATURES = [
    ("r5", "Return, last week"), ("r21", "Return, last month"), ("r63", "Return, last 3 months"),
    ("r126", "Return, last 6 months"), ("mom", "Return, 12 months skipping last month"),
    ("hi52", "Distance below 52-week high"), ("sma50", "Price vs 50-day average"),
    ("sma200", "Price vs 200-day average"), ("trend", "50-day vs 200-day average"),
    ("vol21", "Volatility, last month"), ("vol63", "Volatility, last 3 months"),
    ("volchg", "Volatility now vs 3 months"), ("dv", "Dollar volume (size)"),
    ("dvchg", "Volume last 20 days vs last 60"), ("dd63", "Deepest drop in last 3 months"),
    ("updays", "Share of up days, last month"), ("smooth", "Smoothness of 3-month rise"),
    ("pull", "Pullback from 1-month high"),
    # classic indicators
    ("rsi", "RSI 14 (Wilder/RMA)"), ("macdh", "MACD histogram (12/26/9)"), ("macd", "MACD line vs price"),
    ("ema9_21", "EMA 9 vs EMA 21"), ("ema20", "Price vs EMA 20"), ("bbpct", "Bollinger %B (20, 2)"),
    ("bbw", "Bollinger band width (squeeze)"), ("atr", "ATR 14 as % of price"), ("adx", "ADX 14 (trend strength)"),
    ("di", "+DI minus -DI (trend direction)"), ("stoch", "Stochastic %K 14"), ("obv", "OBV trend, 20 days"),
]
WARM = 150         # days of history used to warm up the EMA/RMA-based indicators
MARKET = [("spy21", "S&P 500 return, last month"), ("spy200", "S&P 500 vs its 200-day average")]


def _rank(x):
    """Percentile rank (0..1) among the finite values; NaN stays NaN."""
    out = np.full(x.shape, np.nan, np.float32)
    ok = np.isfinite(x)
    n = ok.sum()
    if n > 1:
        order = np.argsort(np.argsort(x[ok]))
        out[ok] = order / (n - 1)
    return out


def _ema(x, span, wilder=False):
    """EMA along time of a (stocks x days) window; Wilder's RMA when wilder=True. NaNs keep the last value."""
    a = 1 / span if wilder else 2 / (span + 1)
    e = x[:, 0].copy()
    for k in range(1, x.shape[1]):
        v = x[:, k]
        e = np.where(np.isnan(e), v, np.where(np.isnan(v), e, e + a * (v - e)))
    return e


def _ema_series(x, span):
    a = 2 / (span + 1)
    out = np.empty_like(x)
    e = x[:, 0].copy()
    out[:, 0] = e
    for k in range(1, x.shape[1]):
        v = x[:, k]
        e = np.where(np.isnan(e), v, np.where(np.isnan(v), e, e + a * (v - e)))
        out[:, k] = e
    return out


def indicators_at(t, Cf, Hf, Lf, DV):
    """RSI, MACD, EMAs, Bollinger, ATR, ADX, Stochastic and OBV at the close of day t (past data only)."""
    with np.errstate(invalid="ignore", divide="ignore"):
        return _indicators(t, Cf, Hf, Lf, DV)


def _indicators(t, Cf, Hf, Lf, DV):
    c = Cf[:, t - WARM:t + 1].astype(float)
    h = Hf[:, t - WARM:t + 1].astype(float)
    lo = Lf[:, t - WARM:t + 1].astype(float)
    dv = DV[:, t - WARM:t + 1].astype(float)
    p = c[:, -1]
    d = np.diff(c, axis=1)
    up, dn = _ema(np.fmax(d, 0), 14, True), _ema(np.fmax(-d, 0), 14, True)
    rsi = 100 - 100 / (1 + up / dn)
    macd_s = _ema_series(c, 12) - _ema_series(c, 26)
    signal = _ema(macd_s, 9)
    sma20, sd20 = np.mean(c[:, -20:], axis=1), np.std(c[:, -20:], axis=1)
    pc = c[:, :-1]
    tr = np.fmax(h[:, 1:] - lo[:, 1:], np.fmax(np.abs(h[:, 1:] - pc), np.abs(lo[:, 1:] - pc)))
    atr = _ema(tr, 14, True)
    upm, dnm = h[:, 1:] - h[:, :-1], lo[:, :-1] - lo[:, 1:]
    pdm = np.where((upm > dnm) & (upm > 0), upm, 0.0)
    ndm = np.where((dnm > upm) & (dnm > 0), dnm, 0.0)
    atr_s = _ema_series(tr, 27)          # Wilder 14 == EMA span 27
    pdi = 100 * _ema_series(pdm, 27) / atr_s
    ndi = 100 * _ema_series(ndm, 27) / atr_s
    dx = 100 * np.abs(pdi - ndi) / (pdi + ndi)
    adx = _ema(dx[:, 20:], 14, True)
    hh, ll = np.max(h[:, -14:], axis=1), np.min(lo[:, -14:], axis=1)
    sgn = np.sign(d[:, -20:])
    return {
        "rsi": rsi, "macdh": (macd_s[:, -1] - signal) / p, "macd": macd_s[:, -1] / p,
        "ema9_21": _ema(c, 9) / _ema(c, 21) - 1, "ema20": p / _ema(c, 20) - 1,
        "bbpct": (p - (sma20 - 2 * sd20)) / (4 * sd20), "bbw": 4 * sd20 / sma20, "atr": atr / p,
        "adx": adx, "di": pdi[:, -1] - ndi[:, -1], "stoch": (p - ll) / (hh - ll),
        "obv": np.nansum(sgn * dv[:, -20:], axis=1) / np.nansum(dv[:, -20:], axis=1),
    }


def features_at(t, C, Cf, DV, spy, Hf=None, Lf=None):
    """Facts known at the close of day t, for every stock, plus which stocks are eligible."""
    with warnings.catch_warnings(), np.errstate(invalid="ignore", divide="ignore"):
        warnings.simplefilter("ignore", RuntimeWarning)
        p = Cf[:, t].astype(float)
        alive = ~np.isnan(C[:, t - 4:t + 1]).all(axis=1)
        adv = np.nanmean(DV[:, t - 19:t + 1], axis=1).astype(float)
        adv60 = np.nanmean(DV[:, t - 59:t + 1], axis=1).astype(float)
        elig = alive & np.isfinite(Cf[:, t - 252]) & (p >= config.MIN_PRICE) & (adv >= config.MIN_DOLLAR_VOLUME)
        ret = lambda a, b: Cf[:, t - a].astype(float) / Cf[:, t - b] - 1
        lr = np.diff(np.log(Cf[:, t - 63:t + 1].astype(float)), axis=1)
        s50 = np.nanmean(Cf[:, t - 49:t + 1], axis=1)
        s200 = np.nanmean(Cf[:, t - 199:t + 1], axis=1)
        seg = Cf[:, t - 62:t + 1].astype(float)
        dd = np.nanmin(seg / np.fmax.accumulate(seg, axis=1) - 1, axis=1)
        # smoothness: how straight the 3-month log-price line is (R squared of a straight-line fit)
        y = np.log(seg)
        xs = np.arange(y.shape[1]) - (y.shape[1] - 1) / 2
        slope = np.nansum((y - np.nanmean(y, axis=1, keepdims=True)) * xs, axis=1) / (xs ** 2).sum()
        fit = slope[:, None] * xs + np.nanmean(y, axis=1, keepdims=True)
        r2 = 1 - np.nansum((y - fit) ** 2, axis=1) / np.nansum((y - np.nanmean(y, axis=1, keepdims=True)) ** 2, axis=1)
        raw = {
            "r5": ret(0, 5), "r21": ret(0, 21), "r63": ret(0, 63), "r126": ret(0, 126), "mom": ret(21, 252),
            "hi52": p / np.nanmax(Cf[:, t - 251:t + 1], axis=1) - 1, "sma50": p / s50 - 1, "sma200": p / s200 - 1,
            "trend": s50 / s200 - 1, "vol21": np.nanstd(lr[:, -21:], axis=1), "vol63": np.nanstd(lr, axis=1),
            "dv": np.log(adv), "dd63": dd, "updays": np.nanmean(lr[:, -21:] > 0, axis=1),
            "smooth": r2 * np.sign(slope), "pull": p / np.nanmax(Cf[:, t - 20:t + 1], axis=1) - 1,
        }
        raw["volchg"] = raw["vol21"] / raw["vol63"]
        raw["dvchg"] = adv / adv60
        raw.update(indicators_at(t, Cf, Cf if Hf is None else Hf, Cf if Lf is None else Lf, DV))
        spy21 = spy[t] / spy[t - 21] - 1
        spy200 = spy[t] / np.mean(spy[t - 199:t + 1]) - 1
    X = np.full((C.shape[0], len(FEATURES)), np.nan, np.float32)
    for k, (name, _) in enumerate(FEATURES):
        v = np.where(elig, raw[name], np.nan)
        X[:, k] = _rank(v)
    return elig, X, (spy21, spy200)


def outcome(t, Cf):
    """Next-month result for every stock bought at the close of day t."""
    with np.errstate(invalid="ignore", divide="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)   # stocks not trading that month: no price path
        p0 = Cf[:, t].astype(float)
        path = Cf[:, t + 1:t + HOLD + 1].astype(float) / p0[:, None] - 1
        fwd = path[:, -1]
        low = np.nanmin(path, axis=1)
    fwd = np.where(np.isfinite(fwd), fwd, 0.0)
    good = (fwd >= GOOD_MIN) & (fwd <= GOOD_MAX) & (low >= -MAX_DIP)
    return fwd, good


def _aligned(data, syms, dates, key):
    from .momentum_bt import _ffill
    T = len(dates)
    M = np.full((len(syms), T), np.nan, np.float32)
    for j, s in enumerate(syms):
        b = data[s]
        idx = np.searchsorted(dates, b["d"])
        ok = idx < T
        ok[ok] = dates[idx[ok]] == b["d"][ok]
        M[j, idx[ok]] = b[key][ok]
    return _ffill(M)


def collect(data, sectors, years, progress=print):
    dates, syms, C, Cf, DV, bench, sect = build(data, sectors)
    Hf, Lf = _aligned(data, syms, dates, "h"), _aligned(data, syms, dates, "l")
    T = len(dates)
    spy = bench["SPY"]
    start = max(260, T - int(years * 252) - HOLD - 1)
    ts = list(range(start, T - HOLD - 1, STEP))
    rows = []
    for n, t in enumerate(ts):
        elig, X, mkt = features_at(t, C, Cf, DV, spy, Hf, Lf)
        fwd, good = outcome(t, Cf)
        idx = np.where(elig)[0]
        if len(idx) < 30:
            continue
        rows.append({"t": t, "date": int(dates[t]), "X": X[idx], "fwd": fwd[idx].astype(np.float32),
                     "good": good[idx], "mkt": np.array(mkt, np.float32), "spy_fwd": float(spy[t + HOLD] / spy[t] - 1)})
        if (n + 1) % 26 == 0:
            progress(f"Collected {n + 1}/{len(ts)} weeks")
    return rows


# ------------------------------------------------------------------ model
def design(X, mkt):
    """Features, their squares (so "the middle is best" can be learned) and the market mood."""
    X = np.nan_to_num(X, nan=0.5).astype(np.float64) - 0.5
    m = np.broadcast_to(mkt.astype(np.float64), (len(X), len(mkt)))
    return np.hstack([np.ones((len(X), 1)), X, X ** 2 - 1 / 12, m, X * m[:, :1] * 10])


def fit_logit(A, y, l2=1.0, iters=25):
    w = np.zeros(A.shape[1])
    for _ in range(iters):
        z = np.clip(A @ w, -30, 30)
        p = 1 / (1 + np.exp(-z))
        g = A.T @ (p - y) + l2 * np.r_[0, w[1:]]
        H = l2 * np.diag(np.r_[0, np.ones(len(w) - 1)])
        for i in range(0, len(A), 20_000):                 # in chunks: keeps memory low
            a = A[i:i + 20_000]
            H += (a * (p[i:i + 20_000] * (1 - p[i:i + 20_000]))[:, None]).T @ a
        step = np.linalg.solve(H, g)
        w -= step
        if np.abs(step).max() < 1e-6:
            break
    return w


def _stack(rows, cap=100_000, seed=0):
    """Training matrix, thinned evenly across weeks so it fits a 1GB server."""
    rng = np.random.default_rng(seed)
    frac = min(1.0, cap / max(sum(len(r["good"]) for r in rows), 1))
    A, y = [], []
    for r in rows:
        keep = rng.random(len(r["good"])) < frac
        A.append(design(r["X"][keep], r["mkt"]))
        y.append(r["good"][keep])
    return np.vstack(A), np.concatenate(y).astype(float)  # float64, ~75MB at the cap


def walk_forward(rows, test_years=TEST_YEARS):
    """Each test year: train on everything up to GAP weeks before it; pick in that year only."""
    per_year = 52
    n = len(rows)
    results = []
    for k in range(test_years, 0, -1):
        lo, hi = n - k * per_year, n - (k - 1) * per_year
        train = rows[:max(lo - GAP, 0)]
        test = rows[lo:hi]
        if len(train) < 52 or not test:
            continue
        w = fit_logit(*_stack(train))
        for r in test:
            score = design(r["X"], r["mkt"]) @ w
            top = np.argsort(-score)[:TOP]
            results.append({"date": r["date"], "picked_good": float(r["good"][top].mean()),
                            "base_good": float(r["good"].mean()), "picked_ret": float(r["fwd"][top].mean()),
                            "all_ret": float(r["fwd"].mean()), "spy_ret": r["spy_fwd"], "n": len(r["fwd"]),
                            "year": k, "fwd": r["fwd"], "good": r["good"]})
        results[-1]["weights"] = w
    return results


def profile(rows):
    """Average percentile of each feature among winners vs everyone, older half vs newer half."""
    half = len(rows) // 2
    out = []
    for k, (name, label) in enumerate(FEATURES):
        parts = []
        for seg in (rows[:half], rows[half:]):
            x = np.concatenate([r["X"][:, k] for r in seg])
            g = np.concatenate([r["good"] for r in seg])
            ok = np.isfinite(x)
            x, g = x[ok], g[ok]
            dec = np.minimum((x * 5).astype(int), 4)                       # fifths: lowest .. highest
            parts.append({"winners": float(x[g].mean()), "rates": [float(g[dec == q].mean()) for q in range(5)]})
        out.append({"name": name, "label": label, "old": parts[0], "new": parts[1],
                    "same_way": (parts[0]["winners"] - 0.5) * (parts[1]["winners"] - 0.5) > 0})
    return out


def summarize(rows, wf):
    base = float(np.mean(np.concatenate([r["good"] for r in rows])))
    s = {"weeks": len(rows), "base_rate": base, "profile": profile(rows)}
    if not wf:
        s["verdict"] = ["Not enough history for a walk-forward test."]
        return s
    # monthly, non-overlapping picks (every 4th week) for a fair return comparison
    monthly = wf[::4]
    rng = np.random.default_rng(11)
    rand_good, rand_ret = [], []
    for r in wf:
        idx = np.argsort(rng.random((RANDOM_RUNS, len(r["fwd"]))), axis=1)[:, :TOP]
        rand_good.append(r["good"][idx].mean(axis=1))
    for r in monthly:
        idx = np.argsort(rng.random((RANDOM_RUNS, len(r["fwd"]))), axis=1)[:, :TOP]
        rand_ret.append(r["fwd"][idx].mean(axis=1) - 2 * COST)
    rand_good = np.mean(rand_good, axis=0)
    rand_curve = np.prod(1 + np.array(rand_ret), axis=0)
    yrs = len(monthly) * HOLD / 252
    ann = lambda c: c ** (1 / yrs) - 1
    picked = np.prod([1 + r["picked_ret"] - 2 * COST for r in monthly])
    s["test"] = {
        "weeks": len(wf), "months": len(monthly), "years": yrs,
        "picked_hit": float(np.mean([r["picked_good"] for r in wf])),
        "base_hit": float(np.mean([r["base_good"] for r in wf])),
        "random_hit_p95": float(np.quantile(rand_good, 0.95)),
        "hit_luck": float(np.mean(rand_good < np.mean([r["picked_good"] for r in wf]))),
        "picked_ann": float(ann(picked)), "spy_ann": float(ann(np.prod([1 + r["spy_ret"] for r in monthly]))),
        "all_ann": float(ann(np.prod([1 + r["all_ret"] for r in monthly]))),
        "random_ann_median": float(np.median(ann(rand_curve))), "random_ann_p95": float(np.quantile(ann(rand_curve), 0.95)),
        "ret_luck": float(np.mean(ann(rand_curve) < ann(picked))),
        "by_year": [{"year_back": k,
                     "picked_hit": float(np.mean([r["picked_good"] for r in wf if r["year"] == k])),
                     "base_hit": float(np.mean([r["base_good"] for r in wf if r["year"] == k])),
                     "picked_ret": float(np.prod([1 + r["picked_ret"] - 2 * COST for r in monthly if r["year"] == k]) - 1),
                     "spy_ret": float(np.prod([1 + r["spy_ret"] for r in monthly if r["year"] == k]) - 1)}
                    for k in sorted({r["year"] for r in wf}, reverse=True)],
    }
    s["verdict"] = verdict(s)
    return s


def verdict(s):
    t = s["test"]
    out = [f"In years the model never saw, {t['picked_hit'] * 100:.0f}% of its picks were sensible winners, "
           f"vs {t['base_hit'] * 100:.0f}% of all stocks (random picks reach {t['random_hit_p95'] * 100:.0f}% only 5% of the time).",
           f"Returns: picks {pct(t['picked_ann'])} a year vs SPY {pct(t['spy_ann'])}, average stock {pct(t['all_ann'])}, "
           f"random picks {pct(t['random_ann_median'])} (top 5% {pct(t['random_ann_p95'])})."]
    finds = t["hit_luck"] >= 0.95
    pays = t["ret_luck"] >= 0.95 and t["picked_ann"] > t["spy_ann"] + 0.02
    steady = all(y["picked_ret"] > y["spy_ret"] for y in t["by_year"])
    if finds and pays and steady:
        out.append("The patterns found sensible winners more often than luck AND beat SPY in every test year. "
                   "Worth running on paper next to the current system.")
    elif finds and not pays:
        out.append("The patterns do find sensible winners more often than luck, but not enough to beat holding "
                   "SPY after costs. Useful as a filter at most; not a reason to trade.")
    elif finds:
        out.append("Better than luck overall, but not in every test year: promising, not proven.")
    else:
        out.append("The patterns did not hold up in unseen years: what the winners had in common was mostly "
                   "hindsight. Holding SPY remains the honest choice.")
    return out


def pct(x, d=1):
    return "–" if x is None or not np.isfinite(x) else f"{x * 100:+.{d}f}%"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Learn what sensible winners looked like beforehand")
    ap.add_argument("--years", type=float, default=6)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    from .backtest import delisted_symbols, fetch_bars, load_universe, OUT_DIR
    from .clients import Alpaca
    syms, sectors = load_universe()
    if not syms:
        print("No universe yet.")
        return 1
    print(f"Pattern study: {len(syms)} stocks over {args.years:g} years.")
    alpaca = Alpaca()
    gone = delisted_symbols(alpaca, set(syms))
    data = fetch_bars(alpaca, syms + gone + ["MTUM", "IWM"], args.years)
    rows = collect(data, sectors, args.years)
    del data
    print("Training and testing (a minute or two)...")
    wf = walk_forward(rows)
    s = summarize(rows, wf)
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "pattern_summary.json"), "w") as fh:
        json.dump(s, fh, indent=1, default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o))
    print(f"\nSensible winner = +{GOOD_MIN * 100:.0f}% to +{GOOD_MAX * 100:.0f}% in a month, never more than "
          f"{MAX_DIP * 100:.0f}% below the buy price. {s['base_rate'] * 100:.1f}% of all stock-months qualified.")
    print("\nWHAT WINNERS LOOKED LIKE (chance of a sensible winner, lowest fifth -> highest fifth of each fact)")
    print(f"{'':42s} {'older years':>32s}   {'newer years':>32s}  held?")
    for f in sorted(s["profile"], key=lambda f: -abs(f["new"]["winners"] - 0.5)):
        fmt = lambda r: " ".join(f"{x * 100:5.1f}" for x in r)
        print(f"{f['label'][:42]:42s} {fmt(f['old']['rates']):>32s}   {fmt(f['new']['rates']):>32s}  "
              f"{'yes' if f['same_way'] else 'NO'}")
    if "test" in s:
        t = s["test"]
        print(f"\nWALK-FORWARD TEST ({t['years']:.1f} unseen years, top {TOP} picks, 0.10% cost per trade)")
        for y in t["by_year"]:
            print(f"  {y['year_back']} year(s) back: winners {y['picked_hit'] * 100:4.1f}% vs {y['base_hit'] * 100:4.1f}% base | "
                  f"picks {pct(y['picked_ret'])} vs SPY {pct(y['spy_ret'])}")
    print("")
    print("\n".join(s["verdict"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
