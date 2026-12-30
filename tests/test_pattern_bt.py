import datetime as dt

import numpy as np

from app import pattern_bt as p


def _bars(c, d, vol=1e7):
    return {"d": d, "c": c, "v": np.full(len(c), vol), "h": c, "l": c, "o": c}


def _market(T, n, seed, planted):
    """n random stocks. If planted, stocks whose last month was quiet and rising keep rising steadily."""
    rng = np.random.default_rng(seed)
    d = np.array([dt.date(2019, 1, 1).toordinal() + i for i in range(T)], np.int32)
    data = {"SPY": _bars(100 * np.exp(np.cumsum(rng.normal(3e-4, .01, T))), d)}
    for i in range(n):
        r = rng.normal(0, .02, T)
        if planted:
            # regimes of 40 days: half the stocks drift up quietly, and the drift persists into the next month
            for a in range(0, T, 40):
                if rng.random() < .3:
                    r[a:a + 80] = rng.normal(.004, .006, len(r[a:a + 80]))
        data[f"S{i}"] = _bars(30 * np.exp(np.cumsum(r)), d)
    return data


def test_outcome_definition():
    Cf = np.array([[10, 10.2, 10.4, 10.6, 11.0]], np.float32)
    old = p.HOLD
    p.HOLD = 4
    try:
        fwd, good = p.outcome(0, Cf)
        assert abs(fwd[0] - 0.10) < 1e-5 and good[0]
        Cf2 = np.array([[10, 9.0, 10.4, 10.6, 11.0]], np.float32)          # dipped 10%: stop would have hit
        assert not p.outcome(0, Cf2)[1][0]
        Cf3 = np.array([[10, 10, 10, 10, 14.0]], np.float32)               # +40%: huge gainer, not the target
        assert not p.outcome(0, Cf3)[1][0]
    finally:
        p.HOLD = old


def test_rank_is_percentile_and_keeps_nan():
    r = p._rank(np.array([3.0, np.nan, 1.0, 2.0]))
    assert list(r[[0, 2, 3]]) == [1.0, 0.0, 0.5] and np.isnan(r[1])


def test_features_use_only_the_past():
    data = _market(600, 40, 0, False)
    rows_a = p.collect(data, {}, 1, progress=lambda *_: None)
    for s in data.values():
        if s is not data["SPY"]:
            s["c"] = s["c"].copy()
            s["c"][-25:] *= 3                                               # change only the last weeks
    rows_b = p.collect(data, {}, 1, progress=lambda *_: None)
    early = [i for i, r in enumerate(rows_a) if r["t"] < 600 - 25 - 1 - p.HOLD]
    assert early and all(np.allclose(rows_a[i]["X"], rows_b[i]["X"], equal_nan=True) for i in early)


def test_logit_learns_a_simple_rule():
    rng = np.random.default_rng(0)
    x = rng.random((5000, 1)).astype(np.float32)
    y = (rng.random(5000) < np.where(x[:, 0] > .7, .6, .1)).astype(float)
    A = p.design(x, np.zeros(2, np.float32))
    w = p.fit_logit(A, y)
    pr = 1 / (1 + np.exp(-(A @ w)))
    assert pr[x[:, 0] > .8].mean() > .45 and pr[x[:, 0] < .5].mean() < .15


def test_finds_planted_pattern_and_rejects_noise():
    for planted in (True, False):
        data = _market(1300, 150, 1, planted)
        rows = p.collect(data, {}, 4.5, progress=lambda *_: None)
        s = p.summarize(rows, p.walk_forward(rows))
        t = s["test"]
        if planted:
            assert t["hit_luck"] >= .95 and t["picked_hit"] > t["base_hit"] + .15
        else:
            assert "did not hold up" in " ".join(s["verdict"]) or t["hit_luck"] < .95


def test_indicators_match_hand_values():
    T = 200
    c = np.linspace(50, 100, T)[None, :].astype(np.float32)               # steady rise
    ind = p.indicators_at(T - 1, c, c * 1.01, c * 0.99, np.full((1, T), 1e7, np.float32))
    assert ind["rsi"][0] > 99                                               # never a down day
    assert ind["ema9_21"][0] > 0 and ind["macd"][0] > 0
    assert ind["adx"][0] > 50 and ind["di"][0] > 0                         # strong uptrend
    assert abs(ind["obv"][0] - 1) < 1e-9                                    # every day up
    assert 0.75 < ind["stoch"][0] <= 1.0
    z = np.r_[np.linspace(100, 50, 100), np.linspace(50, 51, 100)][None, :].astype(np.float32)
    ind = p.indicators_at(T - 1, z, z, z, np.full((1, T), 1e7, np.float32))
    assert ind["bbw"][0] < 0.05                                            # flat: tight bands


def test_rsi_wilder_known_value():
    # alternating +1/-1 moves: average gain == average loss -> RSI 50
    c = (100 + (np.arange(200) % 2)).astype(np.float32)[None, :]
    ind = p.indicators_at(199, c, c, c, np.full((1, 200), 1e7, np.float32))
    assert 45 < ind["rsi"][0] < 55
