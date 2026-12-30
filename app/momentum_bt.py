"""Backtest of a monthly momentum portfolio (the candidate replacement for the swing-trading plan).

Every 21 trading days (about a month) for the last N years it ranks every eligible stock by its
12-month return skipping the latest month (the classic momentum measure), holds the top names in
equal amounts until the next rebalance, and compares the result with simply holding SPY, MTUM
(the momentum index fund) and IWM (small caps). No stops: the monthly rebalance is the exit.

Variants add a market trend filter (stocks only while SPY is above its 200-day average, cash
otherwise), a per-stock trend filter, a cap on the most volatile stocks, different portfolio sizes
and a per-industry cap, so we can see which pieces actually help.

Run on the server:   docker compose exec app python -m app.momentum_bt --years 6

Known limits: no point-in-time fundamentals (no quality filter can be tested), today's industry
labels for the industry cap, cash earns nothing (understates the trend filter a little), Claude's
news veto can't be tested (no news history), and trading costs are an estimate (0.10% per trade).
Stocks that later delisted are included up to their last trade."""
import argparse
import json
import logging
import os
import sys
import warnings

import numpy as np

from . import config

log = logging.getLogger("momentum_bt")
STEP = 21            # rebalance every 21 trading days
LOOK = 252           # 12-month momentum ...
SKIP = 21            # ... skipping the latest month
RANDOM_RUNS = 200   # luck test: portfolios of 15 stocks picked at random each month
COST = 0.001         # 0.10% per trade (spread and slippage), on every dollar bought or sold
BENCH = ("SPY", "MTUM", "IWM")

VARIANTS = [
    # key, label, settings
    ("all", "Baseline: every eligible stock, equal amounts", dict(top=None, everything=True)),
    ("plain", "Momentum top 15, nothing else", dict(top=15)),
    ("mkt", "Top 15 + market filter (cash when SPY < 200-day)", dict(top=15, market=True)),
    ("full", "Top 15 + market filter + stock above 200-day + skip most volatile 20%",
     dict(top=15, market=True, stock_trend=True, vol_cut=0.8)),
    ("full10", "Same, top 10", dict(top=10, market=True, stock_trend=True, vol_cut=0.8)),
    ("full25", "Same, top 25", dict(top=25, market=True, stock_trend=True, vol_cut=0.8)),
    ("full_ind", "Same as top 15 version, max 3 per industry",
     dict(top=15, market=True, stock_trend=True, vol_cut=0.8, per_industry=3)),
    ("nomkt", "Top 15 + stock filters, no market filter", dict(top=15, stock_trend=True, vol_cut=0.8)),
]


# ------------------------------------------------------------------ data
def build(data, sectors):
    """Align every symbol on SPY's trading days. Returns dates, symbols, raw closes (NaN where no
    trade), forward-filled closes, dollar volume, and the benchmark rows."""
    dates = data["SPY"]["d"]
    T = len(dates)
    syms = [s for s in data if s not in BENCH]
    C = np.full((len(syms), T), np.nan, np.float32)      # float32: fits a 1GB server
    DV = np.full((len(syms), T), np.nan, np.float32)
    for j, s in enumerate(syms):
        b = data[s]
        idx = np.searchsorted(dates, b["d"])
        ok = (idx < T)
        ok[ok] = dates[idx[ok]] == b["d"][ok]
        C[j, idx[ok]] = b["c"][ok]
        DV[j, idx[ok]] = (b["c"] * b["v"])[ok]
    bench = {}
    for s in BENCH:
        if s in data:
            b = data[s]
            idx = np.searchsorted(dates, b["d"])
            ok = (idx < T)
            ok[ok] = dates[idx[ok]] == b["d"][ok]
            row = np.full(T, np.nan)
            row[idx[ok]] = b["c"][ok]
            bench[s] = _ffill(row[None, :])[0]
    return dates, syms, C, _ffill(C), DV, bench, [sectors.get(s, "Unknown") for s in syms]


def _ffill(a):
    """Forward-fill NaNs along time (axis 1). A stock that stops trading keeps its last price, which
    means its money sits idle (as cash) until the next rebalance."""
    out = a.copy()
    mask = np.isnan(out)
    idx = np.where(~mask, np.arange(out.shape[1]), 0)
    np.maximum.accumulate(idx, axis=1, out=idx)
    out = out[np.arange(out.shape[0])[:, None], idx]
    out[np.isnan(a[np.arange(a.shape[0])[:, None], idx])] = np.nan
    return out


# ------------------------------------------------------------------ selection
def pick(t, C, Cf, DV, sect, spy, opts):
    """The stocks this variant holds from day t, using only data up to day t."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)     # empty slices for stocks not trading yet
        return _pick(t, C, Cf, DV, sect, spy, opts)


def _pick(t, C, Cf, DV, sect, spy, opts):
    if opts.get("market"):
        sma = np.nanmean(spy[t - 199:t + 1])
        if spy[t] < sma:
            return []                                   # market below its 200-day: stay in cash
    alive = ~np.isnan(C[:, t - 4:t + 1]).all(axis=1)   # traded in the last week
    p_now, p_skip, p_old = Cf[:, t], Cf[:, t - SKIP], Cf[:, t - LOOK]
    with np.errstate(invalid="ignore", divide="ignore"):
        mom = p_skip / p_old - 1
        adv = np.nanmean(DV[:, t - 19:t + 1], axis=1)
    ok = alive & np.isfinite(mom) & (p_now >= config.MIN_PRICE) & (adv >= config.MIN_DOLLAR_VOLUME)
    if opts.get("stock_trend"):
        with np.errstate(invalid="ignore"):
            sma = np.nanmean(Cf[:, t - 199:t + 1], axis=1)
            ok &= p_now > sma
    if opts.get("vol_cut"):
        seg = Cf[:, t - 63:t + 1]
        with np.errstate(invalid="ignore", divide="ignore"):
            vol = np.nanstd(np.diff(np.log(seg), axis=1), axis=1)
        cut = np.nanquantile(vol[ok], opts["vol_cut"]) if ok.sum() > 20 else np.inf
        ok &= vol <= cut
    cand = np.where(ok)[0]
    if opts.get("everything"):
        return list(cand)
    order = cand[np.argsort(-mom[cand])]
    top, cap = opts["top"], opts.get("per_industry")
    if not cap:
        return list(order[:top])
    out, count = [], {}
    for j in order:
        k = sect[j]
        if count.get(k, 0) < cap:
            out.append(j)
            count[k] = count.get(k, 0) + 1
            if len(out) == top:
                break
    return out


def run(data, sectors, years, variants=VARIANTS, progress=print):
    dates, syms, C, Cf, DV, bench, sect = build(data, sectors)
    T = len(dates)
    start = max(LOOK + 5, T - int(years * 252) - 1)
    starts = list(range(start, T - 1, STEP))
    res = {k: {"rets": [], "held": [], "turnover": []} for k, _, _ in variants}
    bret = {s: [] for s in bench}
    prev = {k: set() for k, _, _ in variants}
    rng = np.random.default_rng(7)
    rand = np.zeros((RANDOM_RUNS, len(starts)))
    for n, t0 in enumerate(starts):
        t1 = min(t0 + STEP, T - 1)
        for s, row in bench.items():
            bret[s].append(row[t1] / row[t0] - 1)
        for k, _, opts in variants:
            held = pick(t0, C, Cf, DV, sect, bench["SPY"], opts)
            if held:
                r = Cf[held, t1].astype(float) / Cf[held, t0] - 1
                r = np.where(np.isfinite(r), r, 0.0)
                gross = float(np.mean(r))
            else:
                gross = 0.0
            new = set(held)
            n_old, n_new = max(len(prev[k]), 1), max(len(new), 1)
            # dollars traded as a share of the account: sells of names dropped + buys of names added
            sold = len(prev[k] - new) / n_old if prev[k] else 0.0
            bought = len(new - prev[k]) / n_new if new else 0.0
            turn = sold + bought
            res[k]["rets"].append(gross - COST * turn)
            res[k]["held"].append(len(held))
            res[k]["turnover"].append(turn)
            prev[k] = new
        # luck test: same size and the same trading cost as the plain momentum portfolio that month
        elig = pick(t0, C, Cf, DV, sect, bench["SPY"], {"top": None, "everything": True})
        if len(elig) >= 15:
            r_all = Cf[elig, t1].astype(float) / Cf[elig, t0] - 1
            r_all = np.where(np.isfinite(r_all), r_all, 0.0)
            idx = np.argsort(rng.random((RANDOM_RUNS, len(elig))), axis=1)[:, :15]
            cost = COST * (res["plain"]["turnover"][-1] if "plain" in res else 1.0)
            rand[:, n] = r_all[idx].mean(axis=1) - cost
        if len(res[variants[0][0]]["rets"]) % 12 == 0:
            progress(f"Tested {len(res[variants[0][0]]['rets'])}/{len(starts)} months")
    return {"variants": res, "bench": bret, "first": int(dates[starts[0]]), "last": int(dates[-1]),
            "months": len(starts), "random": rand}


# ------------------------------------------------------------------ summary
def stats(rets):
    r = np.asarray(rets, float)
    if not len(r):
        return {}
    curve = np.cumprod(1 + r)
    years = len(r) / 12
    peak = np.maximum.accumulate(curve)
    half = len(r) // 2
    return {"cagr": curve[-1] ** (1 / years) - 1 if years else None,
            "vol": float(np.std(r) * np.sqrt(12)),
            "max_dd": float(np.min(curve / peak - 1)),
            "total": float(curve[-1] - 1),
            "first_half": float(np.prod(1 + r[:half]) ** (12 / max(half, 1)) - 1),
            "second_half": float(np.prod(1 + r[half:]) ** (12 / max(len(r) - half, 1)) - 1),
            "last_12": float(np.prod(1 + r[-12:]) - 1)}


def summarize(out, variants=VARIANTS):
    spy = np.asarray(out["bench"]["SPY"], float)
    mtum = np.asarray(out["bench"].get("MTUM") or [np.nan] * len(spy), float)
    rand = out.get("random")
    rand_cagr = (np.prod(1 + rand, axis=1) ** (12 / rand.shape[1]) - 1) if rand is not None and rand.size else None
    s = {"months": out["months"], "bench": {k: stats(v) for k, v in out["bench"].items()}, "variants": []}
    for k, label, _ in variants:
        v = out["variants"][k]
        r = np.asarray(v["rets"], float)
        row = {"key": k, "label": label, **stats(r),
               "beat_spy": float(np.mean(r > spy)), "beat_mtum": float(np.nanmean(r > mtum)) if np.isfinite(mtum).any() else None,
               "in_cash": float(np.mean(np.asarray(v["held"]) == 0)),
               "turnover": float(np.mean(v["turnover"]))}
        if rand_cagr is not None:
            row["luck_pct"] = float(np.mean(rand_cagr < row["cagr"]))   # share of random portfolios it beat
        s["variants"].append(row)
    if rand_cagr is not None:
        s["random"] = {"median": float(np.median(rand_cagr)), "p90": float(np.quantile(rand_cagr, 0.9)),
                       "p95": float(np.quantile(rand_cagr, 0.95))}
    s["verdict"] = verdict(s)
    return s


def verdict(s):
    b = s["bench"]
    spy, mtum = b.get("SPY", {}).get("cagr"), b.get("MTUM", {}).get("cagr")
    base = next((x for x in s["variants"] if x["key"] == "all"), None)
    best = max((x for x in s["variants"] if x["key"] != "all"), key=lambda x: x.get("cagr") or -9)
    out = [f"Best variant: {best['label']}: {pct(best['cagr'])} a year vs SPY {pct(spy)}"
           + (f" and MTUM {pct(mtum)}" if mtum is not None else "") + "."]
    if base:
        out.append(f"Owning every eligible stock in equal amounts did {pct(base['cagr'])} a year: the part of the "
                   "result that comes from momentum is the gap between that and the best variant.")
    hurdle = max(x for x in (spy, mtum, base and base["cagr"]) if x is not None)
    consistent = (best["first_half"] > (b["SPY"]["first_half"]) and best["second_half"] > b["SPY"]["second_half"])
    lucky = best.get("luck_pct")
    if lucky is not None:
        out.append(f"Luck test: it beat {lucky * 100:.0f}% of {RANDOM_RUNS} portfolios of 15 stocks picked at random "
                   f"(random median {pct(s['random']['median'])}, top 5% {pct(s['random']['p95'])}). "
                   "Below 95% means the result could be luck.")
    if lucky is not None and lucky < 0.95:
        out.append("Not clearly better than random picks: no proven edge. Holding MTUM/SPY is the honest choice.")
    elif best["cagr"] > hurdle + 0.02 and consistent:
        out.append("It beat the benchmarks and the equal-amount baseline by more than 2 points a year, in both halves of the test. "
                   "Worth running on paper next to the current system.")
    elif best["cagr"] > hurdle:
        out.append("It beat the benchmarks, but by a thin margin or not in both halves: too close to trust "
                   "after AI costs and real-world slippage. Holding MTUM/SPY is the honest alternative.")
    else:
        out.append("It did not beat simply holding the index funds. Holding MTUM or SPY is the better system.")
    out.append(f"Worst drop: {pct(best['max_dd'])} vs SPY {pct(b['SPY']['max_dd'])}.")
    return out


def pct(x, d=1):
    return "–" if x is None or not np.isfinite(x) else f"{x * 100:+.{d}f}%"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Backtest a monthly momentum portfolio")
    ap.add_argument("--years", type=float, default=6)
    ap.add_argument("--survivors-only", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    from .backtest import delisted_symbols, fetch_bars, load_universe, OUT_DIR
    from .clients import Alpaca
    syms, sectors = load_universe()
    if not syms:
        print("No universe yet: let Stock Scout finish its first full load, then run this again.")
        return 1
    print(f"Momentum backtest: {len(syms)} stocks over {args.years:g} years (first run downloads history)...")
    alpaca = Alpaca()
    gone = [] if args.survivors_only else delisted_symbols(alpaca, set(syms))
    data = fetch_bars(alpaca, syms + gone + ["MTUM", "IWM"], args.years)
    out = run(data, sectors, args.years)
    s = summarize(out)
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "momentum_summary.json"), "w") as fh:
        json.dump(s, fh, indent=1, default=str)
    print(f"\nRESULTS ({s['months']} months, 0.10% cost per trade)")
    print(f"{'':58s} {'a year':>8s} {'worst':>8s} {'1st half':>9s} {'2nd half':>9s} {'beat SPY':>9s} {'cash':>6s} {'turnover':>9s} {'vs luck':>8s}")
    for k, b in s["bench"].items():
        print(f"{'Hold ' + k:58s} {pct(b['cagr']):>8s} {pct(b['max_dd'], 0):>8s} {pct(b['first_half']):>9s} {pct(b['second_half']):>9s}")
    for v in s["variants"]:
        print(f"{v['label'][:58]:58s} {pct(v['cagr']):>8s} {pct(v['max_dd'], 0):>8s} {pct(v['first_half']):>9s} "
              f"{pct(v['second_half']):>9s} {v['beat_spy'] * 100:8.0f}% {v['in_cash'] * 100:5.0f}% {v['turnover'] * 100:8.0f}% {v.get('luck_pct', 0) * 100:7.0f}%")
    print("")
    print("\n".join(s["verdict"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
