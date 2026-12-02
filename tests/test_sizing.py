import datetime as dt
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402

from app import sizing  # noqa: E402


def pf(equity, cash, positions=(), pending=()):
    return {"account": {"equity": equity, "cash": cash}, "positions": list(positions), "pending": list(pending)}


def pos(sym, qty, avg, price, stop):
    return {"symbol": sym, "qty": qty, "avg": avg, "price": price, "stop": {"price": stop} if stop else None}


def test_real_account_today_is_full():
    p = pf(499.01, 68.03, [pos("KNSA", 1, 102.47, 102.15, 93.94), pos("PLMR", 2, 164.75, 164.21, 153.50)])
    snap = sizing.account_snapshot(p)
    assert snap["open_risk"] == pytest.approx(31.03, abs=0.01)
    s = sizing.suggest(snap, {"symbol": "GCT", "entry": 68.31, "stop": 58.42, "conviction": 3}, "caution")
    assert s["shares"] == 0 and "no room" in s["why_zero"]


def test_breakeven_stops_free_up_risk():
    p = pf(499.01, 268.0, [pos("PLMR", 2, 164.75, 180, 164.75)])        # stop at breakeven -> no capital at risk
    snap = sizing.account_snapshot(p)
    assert snap["open_risk"] == 0
    s = sizing.suggest(snap, {"symbol": "OSW", "entry": 32.59, "stop": 30.08, "conviction": 4}, "uptrend")
    # 2% of 499 = 9.98 / 2.51 = 3 shares; cash free = 268 - 49.9 = 218 -> 6; 35% = 174.6 -> 5
    assert s["shares"] == 3 and s["risk_dollars"] == pytest.approx(7.53, abs=0.01) and s["fits"]


def test_one_share_too_risky_says_skip():
    snap = sizing.account_snapshot(pf(500, 400))
    s = sizing.suggest(snap, {"symbol": "IDXX", "entry": 715, "stop": 668, "conviction": 4}, "uptrend")
    assert s["shares"] == 0 and "1 share risks" in s["why_zero"] and s["one_share_risk_pct"] == pytest.approx(0.094, abs=0.001)


def test_multipliers_and_caps_bigger_account():
    snap = sizing.account_snapshot(pf(10000, 10000))
    s = sizing.suggest(snap, {"symbol": "X", "entry": 50, "stop": 47, "conviction": 4}, "uptrend")
    assert s["shares"] == 66 and not s["limits"]
    s = sizing.suggest(snap, {"symbol": "X", "entry": 50, "stop": 47, "conviction": 5, "top_pick": True}, "uptrend")
    assert s["shares"] == 70 and any("one-stock" in l for l in s["limits"])          # 1.5x capped by 35%
    s = sizing.suggest(snap, {"symbol": "X", "entry": 50, "stop": 47, "conviction": 4}, "downtrend")
    assert s["shares"] == 33
    soon = (dt.date.today() + dt.timedelta(days=10)).isoformat()
    s = sizing.suggest(snap, {"symbol": "X", "entry": 50, "stop": 47, "conviction": 4, "earnings": soon,
                              "horizon_days": 42}, "uptrend")
    assert s["shares"] == 33 and any("earnings" in x for x in s["steps"])
    s = sizing.suggest(snap, {"symbol": "X", "entry": 50, "stop": 47, "conviction": 1}, "uptrend")
    assert s["shares"] == 0 and "conviction" in s["why_zero"]


def test_pending_buys_count_against_cash_and_risk():
    p = pf(10000, 10000, pending=[{"qty": "100", "filled_qty": "0", "limit_price": "80", "stop": {"price": 72}}])
    snap = sizing.account_snapshot(p)
    assert snap["pending_cost"] == 8000 and snap["open_risk"] == 800
    s = sizing.suggest(snap, {"symbol": "X", "entry": 50, "stop": 47, "conviction": 4}, "uptrend")
    # cash: 10000 - 8000 - 1000 = 1000 -> 20 shares; risk room 600-800 <0 -> 0
    assert s["shares"] == 0


def test_industry_cap():
    p = pf(10000, 6000, [pos("A", 80, 50, 50, 45)])          # $4000 in Banking
    snap = sizing.account_snapshot(p)
    s = sizing.suggest(snap, {"symbol": "B", "entry": 50, "stop": 47, "conviction": 4, "sector": "Banking"},
                       "uptrend", sectors={"A": "Banking"})
    assert s["shares"] == 20 and any("industry" in l for l in s["limits"])           # 50% - 40% = $1000


def test_suggest_all_best_fit():
    state = {"regime": {"level": "uptrend"},
             "picks": [{"symbol": "BIG", "conviction": 4, "plan": {"entry_high": 700, "stop": 650}},
                       {"symbol": "OK", "conviction": 4, "plan": {"entry_high": 30, "stop": 28}}],
             "top_pick": {"decision": "buy", "symbol": "BIG"}}
    res = sizing.suggest_all(pf(500, 450), state)
    assert res["by_symbol"]["BIG"]["shares"] == 0 and res["best_fit"] == "OK"
    assert res["by_symbol"]["OK"]["shares"] == 5
