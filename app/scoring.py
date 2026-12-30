"""Quant screen for a days-to-months holding horizon.

Pure functions: history + latest snapshot in, scored rows out. Every score is a
mix of cross-sectional percentile ranks, so it adapts to whatever the market is
doing rather than relying on fixed thresholds.
"""
import math

import numpy as np

from . import config

# Weights (sum of positive parts = 90, rescaled to 0-100)
W_MOMENTUM = 30     # 3-6 month return, skipping the last week
W_SHORT_RS = 10     # 1 month return
W_TREND = 20        # above 50d, 50d above 200d, 50d rising
W_NEAR_HIGH = 15    # close to 52-week high
W_ACCUM = 10        # up-day volume vs down-day volume (50d)
W_VOL_TODAY = 5     # unusual volume today on an up day
MAX_POSITIVE = 90


def _sma(a, n):
    return float(np.mean(a[-n:])) if len(a) >= n else float("nan")


def features(hist, snap, session_frac, spy_feat=None):
    """hist: dict of numpy arrays c,h,l,v,(t dates) for COMPLETED sessions.
    snap: dict price, day_volume, day_high, day_low, prev_close, day_date or None.
    Returns dict or None if not enough data."""
    c, h, l, v = hist["c"], hist["h"], hist["l"], hist["v"]
    if len(c) < 130:
        return None

    # completed-day stats (before appending today)
    adv20 = float(np.mean(c[-20:] * v[-20:]))
    avgvol20 = float(np.mean(v[-20:]))

    today_vol = 0.0
    if snap and snap.get("price"):
        price = float(snap["price"])
        if snap.get("is_new_day", True):
            c = np.append(c, price)
            h = np.append(h, max(snap.get("day_high") or price, price))
            l = np.append(l, min(snap.get("day_low") or price, price))
            v = np.append(v, snap.get("day_volume") or 0)
            today_vol = float(snap.get("day_volume") or 0)
        else:
            c = c.copy(); c[-1] = price
    price = float(c[-1])
    prev_close = float(c[-2])

    def ret(k):
        return float(c[-1] / c[-1 - k] - 1) if len(c) > k else float("nan")

    r1w, r1m, r3m, r6m = ret(5), ret(21), ret(63), ret(126)
    r6m_skip = float(c[-6] / c[-127] - 1) if len(c) > 127 else r3m
    mom = 0.4 * r3m + 0.6 * r6m_skip

    sma20, sma50, sma200 = _sma(c, 20), _sma(c, 50), _sma(c, 200)
    sma50_prev = float(np.mean(c[-60:-10])) if len(c) >= 60 else float("nan")
    high252 = float(np.max(h[-252:]))
    low252 = float(np.min(l[-252:]))

    prevc = c[:-1]
    tr = np.maximum(h[1:] - l[1:], np.maximum(abs(h[1:] - prevc), abs(l[1:] - prevc)))
    atr = float(np.mean(tr[-14:]))

    d = np.diff(c[-15:])
    gain, loss = d[d > 0].sum() / 14, -d[d < 0].sum() / 14
    rsi = 100.0 if loss == 0 else float(100 - 100 / (1 + gain / loss))

    dc = np.diff(c[-51:])
    vv = v[-50:]
    up_v, dn_v = vv[dc > 0].sum(), vv[dc < 0].sum()
    updown = float(up_v / dn_v) if dn_v > 0 else 3.0

    vol_ratio = float("nan")
    if today_vol and avgvol20 > 0 and session_frac > 0.05:
        vol_ratio = today_vol / (avgvol20 * session_frac)

    f = dict(price=price, prev_close=prev_close, day_chg=price / prev_close - 1,
             adv20=adv20, r1w=r1w, r1m=r1m, r3m=r3m, r6m=r6m, mom=mom,
             sma20=sma20, sma50=sma50, sma200=sma200, sma50_rising=bool(sma50 > sma50_prev),
             high252=high252, low252=low252, off_high=price / high252 - 1,
             atr=atr, atr_pct=atr / price, rsi=rsi, updown=updown,
             vol_ratio=vol_ratio, ext20=price / sma20 - 1)
    if spy_feat:
        for k in ("r3m", "r6m"):
            if f[k] is not None and spy_feat.get(k) is not None:
                f["rel" + k[1:]] = f[k] - spy_feat[k]
    return {k: (None if isinstance(x, float) and math.isnan(x) else x) for k, x in f.items()}


def _pct_rank(values):
    """Percentile rank 0..1, None stays None."""
    idx = [i for i, x in enumerate(values) if x is not None]
    out = [None] * len(values)
    if not idx:
        return out
    arr = np.array([values[i] for i in idx], dtype=float)
    order = arr.argsort().argsort()
    n = max(len(idx) - 1, 1)
    for j, i in enumerate(idx):
        out[i] = order[j] / n
    return out


def score(rows, earnings_soon=frozenset()):
    """rows: list of dicts with 'symbol' and 'f' (features). Adds 'score', 'parts', 'flags'."""
    if not rows:
        return rows
    ranks = {k: _pct_rank([r["f"].get(k) for r in rows]) for k in ("mom", "r1m", "off_high", "updown")}
    for i, r in enumerate(rows):
        f = r["f"]
        parts = {}
        parts["momentum"] = (ranks["mom"][i] or 0) * W_MOMENTUM
        parts["short_term"] = (ranks["r1m"][i] or 0) * W_SHORT_RS
        t = 0
        if f["sma50"] and f["price"] > f["sma50"]:
            t += 7
        if f["sma50"] and f["sma200"] and f["sma50"] > f["sma200"]:
            t += 7
        if f["sma50_rising"]:
            t += 6
        parts["trend"] = t
        parts["near_high"] = (ranks["off_high"][i] or 0) * W_NEAR_HIGH
        parts["accumulation"] = (ranks["updown"][i] or 0) * W_ACCUM
        vr = f.get("vol_ratio")
        parts["volume_today"] = (min(vr, 3) / 3 * W_VOL_TODAY) if (vr and f["day_chg"] > 0) else 0

        pen, flags = 0, []
        if f["rsi"] > 78:
            pen += 8; flags.append("overbought (RSI %.0f)" % f["rsi"])
        elif f["rsi"] > 70:
            pen += 3
        if f["ext20"] > 0.15:
            pen += 8; flags.append("stretched %.0f%% above 20-day avg" % (f["ext20"] * 100))
        elif f["ext20"] > 0.10:
            pen += 3
        if f["atr_pct"] > 0.07:
            pen += 8; flags.append("very volatile (daily range ~%.0f%%)" % (f["atr_pct"] * 100))
        elif f["atr_pct"] > 0.05:
            pen += 3
        if f["sma200"] and f["price"] < f["sma200"]:
            pen += 5; flags.append("below 200-day average")
        if r["symbol"] in earnings_soon:
            pen += 5; flags.append("earnings within ~1 week")
        parts["penalty"] = -pen

        total = sum(parts.values())
        r["score"] = round(max(0.0, min(100.0, total / MAX_POSITIVE * 100)), 1)
        r["parts"] = {k: round(x, 1) for k, x in parts.items()}
        r["flags"] = flags
    rows.sort(key=lambda r: r["score"], reverse=True)
    return rows


def drop_most_volatile(rows, keep=None):
    """Rows without the most volatile ones (ATR % of price above the keep-th percentile of all rows)."""
    keep = config.VOL_CUT_PCT if keep is None else keep
    vals = [r["f"].get("atr_pct") for r in rows if r["f"].get("atr_pct") is not None]
    if keep >= 1 or len(vals) < 20:
        return rows
    cut = float(np.quantile(vals, keep))
    return [r for r in rows if (r["f"].get("atr_pct") or 0) <= cut]


def pick_with_sector_cap(rows, n, max_per_sector=None):
    max_per_sector = max_per_sector or config.MAX_PER_SECTOR
    out, counts = [], {}
    for r in rows:
        s = r.get("sector") or "Unknown"
        if counts.get(s, 0) >= max_per_sector:
            continue
        counts[s] = counts.get(s, 0) + 1
        out.append(r)
        if len(out) >= n:
            break
    return out


def levels(f):
    """Default ATR-based trade plan: entry zone, stop, target (2:1 reward/risk)."""
    p, atr = f["price"], f["atr"]
    entry_high = p
    entry_low = max(p - atr, f["sma20"] or 0, p * 0.95)
    entry_low = min(entry_low, p)
    stop = entry_low - 1.5 * atr
    stop = max(stop, p * 0.85)                 # never more than 15% below price
    stop = min(stop, entry_low * 0.985)
    mid = (entry_low + entry_high) / 2
    target = mid + 2 * (mid - stop)
    return dict(entry_low=round(entry_low, 2), entry_high=round(entry_high, 2),
                stop=round(stop, 2), target=round(target, 2))


def rule_reason(r, spy=None):
    """Plain-language reason built from the numbers (used when AI is unavailable)."""
    f = r["f"]
    bits = []
    s = "Up %.0f%% over 3 months" % (f["r3m"] * 100) if f["r3m"] >= 0 else "Down %.0f%% over 3 months" % (-f["r3m"] * 100)
    if spy:
        s += " (S&P 500 %+.0f%%)" % (spy["r3m"] * 100)
    bits.append(s)
    if f["off_high"] > -0.03:
        bits.append("trading at/near its 52-week high")
    else:
        bits.append("%.0f%% below its 52-week high" % (-f["off_high"] * 100))
    if f["sma50"] and f["sma200"] and f["price"] > f["sma50"] > f["sma200"]:
        bits.append("above rising 50- and 200-day averages" if f["sma50_rising"] else "above its 50- and 200-day averages")
    if f["updown"] > 1.3:
        bits.append("more volume on up days than down days lately (%.1f×)" % f["updown"])
    if f.get("vol_ratio") and f["vol_ratio"] > 1.5 and f["day_chg"] > 0:
        bits.append("today's volume running %.1f× normal" % f["vol_ratio"])
    return "; ".join(bits) + "."


def regime(spy):
    """Market backdrop from SPY's trend. Returns dict(level, label, text)."""
    if not spy or not spy.get("sma50"):
        return None
    p, s50, s200 = spy["price"], spy["sma50"], spy.get("sma200")
    if s200 and p < s200 and s50 < s200:
        level, label = "downtrend", "Market downtrend"
        text = ("The S&P 500 is below its 200-day average and the 50-day is below the 200-day. "
                "Breakouts fail more often; only the strongest setups, smaller positions.")
    elif p < s50 or (s200 and s50 < s200):
        level, label = "caution", "Market caution"
        text = ("The S&P 500 is below its 50-day average (or its 50-day is under the 200-day). "
                "Be pickier and consider smaller positions.")
    else:
        level, label = "uptrend", "Market uptrend"
        text = "The S&P 500 is above its 50- and 200-day averages: a supportive backdrop for trend trades."
    return {"level": level, "label": label, "text": text,
            "spy_vs_50d": p / s50 - 1, "spy_vs_200d": (p / s200 - 1) if s200 else None}
