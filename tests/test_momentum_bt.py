import datetime as dt

import numpy as np

from app import config, momentum_bt as m


def _bars(closes, start=dt.date(2019, 1, 1), vol=1e7):
    n = len(closes)
    d = np.array([start.toordinal() + i for i in range(n)], np.int32)
    c = np.asarray(closes, float)
    return {"d": d, "c": c, "v": np.full(n, vol), "h": c, "l": c, "o": c}


def _universe(n_days=600):
    t = np.arange(n_days)
    data = {"SPY": _bars(100 * 1.0004 ** t)}
    # strong steady climber, weak decliner, flat; all liquid and over $5
    data["UP"] = _bars(20 * 1.002 ** t)
    data["DOWN"] = _bars(80 * 0.999 ** t)
    data["FLAT"] = _bars(np.full(n_days, 30.0))
    return data


def test_ffill_keeps_last_price_and_leading_nans():
    a = np.array([[np.nan, 1, np.nan, 3, np.nan]])
    out = m._ffill(a)
    assert np.isnan(out[0, 0])
    assert list(out[0, 1:]) == [1, 1, 3, 3]


def test_pick_ranks_by_skip_month_momentum():
    data = _universe()
    dates, syms, C, Cf, DV, bench, sect = m.build(data, {})
    t = 500
    got = [syms[j] for j in m.pick(t, C, Cf, DV, sect, bench["SPY"], {"top": 2})]
    assert got == ["UP", "FLAT"]


def test_market_filter_goes_to_cash_when_spy_below_200_day():
    data = _universe()
    spy = data["SPY"]["c"].copy()
    spy[450:] = spy[450:] * np.linspace(1, 0.6, len(spy) - 450)   # crash
    data["SPY"]["c"] = spy
    dates, syms, C, Cf, DV, bench, sect = m.build(data, {})
    assert m.pick(560, C, Cf, DV, sect, bench["SPY"], {"top": 2, "market": True}) == []
    assert m.pick(560, C, Cf, DV, sect, bench["SPY"], {"top": 2}) != []


def test_stock_trend_filter_drops_names_below_their_200_day():
    data = _universe()
    dates, syms, C, Cf, DV, bench, sect = m.build(data, {})
    got = {syms[j] for j in m.pick(500, C, Cf, DV, sect, bench["SPY"], {"top": 3, "stock_trend": True})}
    assert "DOWN" not in got and "UP" in got


def test_illiquid_and_cheap_stocks_are_excluded():
    data = _universe()
    t = np.arange(600)
    data["THIN"] = _bars(20 * 1.003 ** t, vol=10)                 # best momentum, no volume
    data["PENNY"] = _bars(1 * 1.003 ** t)                         # best momentum, under $5 most of the time
    data["PENNY"]["c"] = np.minimum(data["PENNY"]["c"], config.MIN_PRICE - 1)
    dates, syms, C, Cf, DV, bench, sect = m.build(data, {})
    got = {syms[j] for j in m.pick(500, C, Cf, DV, sect, bench["SPY"], {"top": 5})}
    assert "THIN" not in got and "PENNY" not in got


def test_delisted_stock_is_dropped_after_it_stops_trading():
    data = _universe()
    t = np.arange(400)
    data["GONE"] = _bars(20 * 1.004 ** t)                         # best momentum, then delisted at day 400
    dates, syms, C, Cf, DV, bench, sect = m.build(data, {})
    got = {syms[j] for j in m.pick(500, C, Cf, DV, sect, bench["SPY"], {"top": 5})}
    assert "GONE" not in got


def test_industry_cap():
    data = _universe()
    t = np.arange(600)
    for k in range(4):
        data[f"T{k}"] = _bars((20 + k) * (1.0025 + k * 0.0001) ** t)
    sectors = {f"T{k}": "Tech" for k in range(4)}
    dates, syms, C, Cf, DV, bench, sect = m.build(data, sectors)
    got = [syms[j] for j in m.pick(500, C, Cf, DV, sect, bench["SPY"], {"top": 4, "per_industry": 2})]
    assert sum(s.startswith("T") for s in got) == 2 and "UP" in got


def test_run_charges_costs_and_matches_hand_math():
    data = _universe(700)
    out = m.run(data, {}, years=0.5, variants=[("one", "UP only", {"top": 1})], progress=lambda *_: None)
    r = out["variants"]["one"]["rets"]
    assert out["variants"]["one"]["turnover"][0] == 1.0             # first month: buy only
    assert abs(r[0] - ((1.002 ** m.STEP - 1) - m.COST)) < 1e-5
    assert all(x == 0 for x in out["variants"]["one"]["turnover"][1:])  # same stock every month: no trades
    assert abs(r[1] - (1.002 ** m.STEP - 1)) < 1e-5
    assert len(out["bench"]["SPY"]) == len(r)


def test_summary_and_verdict():
    data = _universe(800)
    out = m.run(data, {}, years=1, variants=[("one", "UP only", {"top": 1})], progress=lambda *_: None)
    s = m.summarize(out, variants=[("one", "UP only", {"top": 1})])
    v = s["variants"][0]
    assert v["cagr"] > s["bench"]["SPY"]["cagr"]
    assert v["beat_spy"] == 1.0 and v["in_cash"] == 0
    assert "beat" in " ".join(s["verdict"]).lower()


def test_everything_baseline_holds_all_eligible():
    data = _universe()
    dates, syms, C, Cf, DV, bench, sect = m.build(data, {})
    got = m.pick(500, C, Cf, DV, sect, bench["SPY"], {"top": None, "everything": True})
    assert len(got) == 3


def test_luck_test_flags_noise():
    rng = np.random.default_rng(3)
    n = 900
    data = {"SPY": _bars(100 * np.exp(np.cumsum(rng.normal(3e-4, .01, n))))}
    for i in range(60):
        data[f"S{i}"] = _bars(30 * np.exp(np.cumsum(rng.normal(2e-4, .02, n))))
    out = m.run(data, {}, years=2, progress=lambda *_: None)
    s = m.summarize(out)
    assert "random" in s and all("luck_pct" in v for v in s["variants"])
    assert out["random"].shape == (m.RANDOM_RUNS, out["months"])
