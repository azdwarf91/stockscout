import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ANTHROPIC_API_KEY"] = "test"
os.environ["FINNHUB_API_KEY"] = "test"

import numpy as np  # noqa: E402

from app import backtest, config  # noqa: E402


def make_data(n_syms=120, days=1000, seed=1):
    rng = np.random.default_rng(seed)
    import datetime as dt
    d0 = dt.date(2023, 1, 2)
    dates, d = [], d0
    while len(dates) < days:
        if d.weekday() < 5:
            dates.append(d.toordinal())
        d += dt.timedelta(days=1)
    dates = np.array(dates, np.int32)
    data = {}
    for i in range(n_syms + 1):
        sym = "SPY" if i == n_syms else f"S{i:03d}"
        # persistent momentum: each stock has a drift regime that lasts ~120 days
        drift = np.repeat(rng.normal(0.0004, 0.0015, days // 120 + 1), 120)[:days]
        r = drift + rng.normal(0, 0.018 if sym != "SPY" else 0.009, days)
        c = 50 * np.exp(np.cumsum(r))
        o = c * (1 + rng.normal(0, 0.003, days))
        h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.006, days)))
        lo = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.006, days)))
        v = rng.integers(400_000, 3_000_000, days).astype(float)
        data[sym] = {"d": dates, "c": c, "o": o, "h": h, "l": lo, "v": v}
    return data


def test_backtest_runs_and_summarizes():
    data = make_data()
    sectors = {s: f"Sec{int(s[1:]) % 9}" for s in data if s != "SPY"}
    periods = backtest.run(data, sectors, 2, progress=lambda *a: None)
    assert len(periods) > 60
    p = periods[0]
    assert len(p["top_symbols"]) == 10 and p["n_eligible"] >= 50
    s = backtest.summarize(periods, 2)
    assert s["weeks"] == len(periods) and s["plan"]["trades"] > 0
    assert set(s["regimes"]) <= {"uptrend", "caution", "downtrend"}
    html = backtest.report_html(s)
    assert "Verdict" in html and "Limits of this test" in html
    # no look-ahead: forward returns use data after the pick date only
    sym = p["top_symbols"][0]
    import datetime as dt
    assert p["date"] < dt.date.fromordinal(int(data[sym]["d"][-1])).isoformat()


def test_plan_simulation_stop_target_gap():
    import numpy as np
    bars = {"c": np.array([100, 101, 103, 99, 98.0]), "o": np.array([100, 100.5, 102, 95, 97.0]),
            "h": np.array([101, 102, 104, 99.5, 99.0]), "l": np.array([99, 100, 101, 94, 96.0])}
    r, how = backtest.simulate_plan(bars, 0, {"stop": 96.0, "target": 108.0})
    assert how == "stop" and r < -1          # gapped below the stop: filled at the open (95)
    r, how = backtest.simulate_plan(bars, 0, {"stop": 90.0, "target": 103.5})
    assert how == "target" and abs(r - 0.35) < 1e-9


def test_variants_and_report():
    data = make_data(seed=3)
    sectors = {s: f"Sec{int(s[1:]) % 9}" for s in data if s != "SPY"}
    periods = backtest.run(data, sectors, 2, progress=lambda *a: None)
    s = backtest.summarize(periods, 2)
    keys = [v["key"] for v in s["variants"]]
    assert keys == [k for k, *_ in backtest.VARIANTS]
    for v in s["variants"]:
        assert set(v["exits"]) <= {k for k, _ in backtest.EXITS}
        assert -1 < v["maxdd"] <= 0
    html = backtest.report_html(s)
    assert "Which version of the screen works best?" in html and "Which exits work best?" in html
    assert "hold the month" in html
    # a version with no target never exits at the target
    r, how = backtest.simulate_plan({"c": np.array([10, 11, 30.0]), "o": np.array([10, 11, 29.0]),
                                     "h": np.array([10, 12, 31.0]), "l": np.array([9.9, 10.5, 28.0])},
                                    0, {"stop": 9.0, "target": None})
    assert how == "time" and abs(r - 20) < 1e-9


def test_delisted_stock_counted_at_last_price():
    data = make_data(n_syms=80, seed=5)
    # make S000 the top momentum stock, then collapse and stop trading mid-period
    b = data["S000"]
    n = len(b["c"])
    cut = n - 200
    boost = np.linspace(1, 3, cut)
    for k in ("c", "o", "h", "l"):
        b[k] = b[k][:cut] * boost
    b["c"][-1] = b["c"][-2] * 0.2
    b["d"], b["v"] = b["d"][:cut], b["v"][:cut]
    sectors = {s: f"Sec{int(s[1:]) % 9}" for s in data if s != "SPY"}
    sectors.pop("S000")                       # stocks that stopped trading have no industry
    periods = backtest.run(data, sectors, 2, progress=lambda *a: None)
    assert periods[0]["delisted_total"] == 1
    hit = [p for p in periods if "S000" in p["top_symbols"]]
    assert hit, "a stock that later stopped trading must still be pickable"
    s = backtest.summarize(periods, 2)
    assert s["delisted_total"] == 1
    assert any(v["ended_pct"] > 0 for v in s["variants"])
    assert "stopped trading" in backtest.report_html(s)


def test_delisted_filter():
    class A:
        h, limiter = {}, None
    import app.clients as c
    rows = [{"symbol": "BUST", "name": "Bust Corp Common Stock", "exchange": "NYSE"},
            {"symbol": "XETF", "name": "Some Index ETF", "exchange": "ARCA"},
            {"symbol": "SPAC", "name": "Blue Acquisition Corp", "exchange": "NASDAQ"},
            {"symbol": "LIVE", "name": "Live Inc", "exchange": "NASDAQ"},
            {"symbol": "AB.WS", "name": "AB Warrants", "exchange": "NYSE"}]

    class R:
        def raise_for_status(self): pass
        def json(self): return rows
    orig = c._get
    c._get = lambda *a, **k: R()
    try:
        assert backtest.delisted_symbols(A(), {"LIVE"}) == ["BUST"]
    finally:
        c._get = orig


def test_gap_events_detects_earnings_style_gap():
    n = 60
    c = np.full(n, 50.0); o = c.copy(); h = c * 1.01; lo = c * 0.99; v = np.full(n, 1e6)
    o[40], c[40], h[40], lo[40], v[40] = 53.0, 54.5, 55.0, 52.8, 5e6        # 6% gap, 5x volume, closes high
    o[50], c[50], h[50], lo[50], v[50] = 52.5, 50.2, 53.0, 50.0, 5e6        # gap but closes near low: no
    last, size, low = backtest.gap_events({"c": c, "o": o, "h": h, "l": lo, "v": v})
    assert last[39] == -1 and last[40] == 40 and last[55] == 40
    assert abs(size[40] - 0.06) < 1e-9 and low[40] == 52.8


def test_gap_variants_in_report():
    data = make_data(seed=7)
    # plant gaps
    for s in list(data)[:30]:
        b = data[s]
        for k in range(300, len(b["c"]), 37):
            b["o"][k] = b["c"][k - 1] * 1.06
            b["c"][k] = b["o"][k] * 1.01
            b["h"][k] = b["c"][k] * 1.002
            b["l"][k] = b["o"][k] * 0.995
            b["v"][k] = 2e7
    sectors = {s: f"Sec{int(s[1:]) % 9}" for s in data if s != "SPY"}
    periods = backtest.run(data, sectors, 2, progress=lambda *a: None)
    s = backtest.summarize(periods, 2)
    keys = {v["key"] for v in s["variants"]}
    assert {"gap_drift", "gap_drift_trend", "gap_plus_score"} <= keys
    assert "Earnings-style gap" in backtest.report_html(s)


def test_dynamic_exits():
    # rises to +1.2R intraday (breakeven), then falls: intraday breakeven exits at ~0, close-based does not move
    c = np.array([100, 101, 104, 99, 97, 96.0]); o = c.copy()
    h = np.array([100, 101, 106.5, 100, 98, 97.0]); lo = np.array([100, 100.5, 103, 98.5, 96.5, 95.5])
    b = {"c": c, "o": o, "h": h, "l": lo}
    r_intra, _ = backtest.simulate_dynamic(b, 0, 95.0, 110.0, 1.0, be="intraday")
    r_close, _ = backtest.simulate_dynamic(b, 0, 95.0, 110.0, 1.0, be="close")
    assert -0.25 < r_intra <= 0          # stopped near breakeven (gapped slightly below it)
    assert r_close < -0.5               # held, ended near the stop
    # trailing locks in a gain on a big run then reversal; no-target lets it run past the 2R target
    c = np.array([100] + [100 + 2 * k for k in range(1, 15)] + [118.0, 110, 105]); o = c.copy()
    h = c + 0.5; lo = c - 0.5
    b = {"c": c, "o": o, "h": h, "l": lo}
    r_t, _ = backtest.simulate_dynamic(b, 0, 95.0, 110.0, 1.0, trail=True)
    r_nt, _ = backtest.simulate_dynamic(b, 0, 95.0, 110.0, 1.0, be="close", trail=True, use_target=False)
    assert abs(r_t - 2.0) < 0.01 and r_nt > 3


def test_dynamic_section_in_report():
    data = make_data(seed=11)
    sectors = {s: f"Sec{int(s[1:]) % 9}" for s in data if s != "SPY"}
    s = backtest.summarize(backtest.run(data, sectors, 2, progress=lambda *a: None), 2)
    assert s["dynamic"]["current"] and "Moving-stop rules" in backtest.report_html(s)


def _bars(c, h=None, l=None, o=None):
    c = np.array(c, float)
    return {"c": c, "o": np.array(o if o else c, float), "h": np.array(h if h else c, float),
            "l": np.array(l if l else c, float)}


def test_entry_styles():
    # day 0..24 flat at 100 with highs of 101; candidate at day 24 (price 100, ATR 2)
    n = 40
    c = [100.0] * n
    h = [101.0] * n
    lo = [99.0] * n
    # day 25: dips to 96 (fills a pullback limit), day 27: breaks out above 101.1, then runs to 120
    lo[25] = 97.0
    for d in range(27, n):
        c[d] = 100 + (d - 26) * 2
        h[d] = c[d] + 1
        lo[d] = c[d] - 1
    b = _bars(c, h, lo)
    f = {"price": 100.0, "atr": 2.0, "sma20": 99.0, "atr_pct": 0.02}
    e = backtest.simulate_entries(b, 24, f)
    pl = backtest.scoring.levels(f)
    k = config.MIN_REWARD_RISK
    assert e["rr_close"] < k                                   # the live rule waits
    ok = (pl["target"] + k * pl["stop"]) / (1 + k)
    assert ok > 97                                             # so the day-25 dip filled it
    assert e["pullback"]["target"] is not None and e["pullback"]["target"] > 1.5
    assert e["breakout"]["target"] is not None and abs(e["breakout"]["target"] - 2.0) < 0.2
    assert e["close"]["target"] > 0
    s = backtest.summarize_entries([{"regime": "caution", "entries": [e]}])
    assert s["caution"]["pullback/target"]["fill"] == 1.0
    assert "pullback limit vs buying strength" in backtest.entries_html({"entries": s})


def test_pullback_fill_day_that_hits_stop_is_a_loss():
    n = 30
    c = [100.0] * n
    lo = [99.5] * n
    lo[25] = 80.0                                              # crashes through limit and stop the same day
    b = _bars(c, [100.5] * n, lo)
    f = {"price": 100.0, "atr": 2.0, "sma20": 99.0, "atr_pct": 0.02}
    e = backtest.simulate_entries(b, 24, f)
    assert e["pullback"]["target"] == -1.0
    assert e["breakout"]["target"] is None                     # never broke out: no fill
