import datetime as dt
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402

from app import config, exits, trading  # noqa: E402
from tests.fakes import FakeBroker  # noqa: E402

F = {"atr": 2.0, "sma20": 108, "sma50": 104, "rsi": 65}


def pos(price, stop=90.0, target=120.0, avg=100.0):
    return {"symbol": "X", "avg": avg, "price": price, "qty": 10,
            "stop": {"price": stop, "limit": None}, "target": {"price": target}}


def rec(**k):
    r = {"R": 10.0, "high": 0, "first_seen": dt.date.today().isoformat(), "plan_at_buy": {"horizon": "3-8 weeks"}}
    r.update(k)
    return r


def test_no_change_below_1R():
    ch = exits.plan_changes("X", pos(105), rec(), F, None)
    assert ch["stop"] == 90 and ch["target"] == 120 and not ch["reasons"]


def test_breakeven_modes():
    from app import config
    try:
        config.BREAKEVEN_MODE = "off"                       # default: no move at +1R
        ch = exits.plan_changes("X", pos(110), rec(), F, None)
        assert ch["stop"] == 90 and not ch["reasons"]
        config.BREAKEVEN_MODE = "intraday"
        ch = exits.plan_changes("X", pos(110), rec(), F, None)
        assert ch["stop"] == 100 and "breakeven" in ch["reasons"][0]
        config.BREAKEVEN_MODE = "close"                     # needs yesterday's close above +1R
        ch = exits.plan_changes("X", pos(110), rec(), dict(F, prev_close=105), None)
        assert ch["stop"] == 90
        ch = exits.plan_changes("X", pos(110), rec(), dict(F, prev_close=111), None)
        assert ch["stop"] == 100
    finally:
        config.BREAKEVEN_MODE = "off"


def test_trailing_after_1_5R_uses_high_and_never_lowers():
    ch = exits.plan_changes("X", pos(116), rec(high=118), F, None)
    assert ch["stop"] == pytest.approx(118 - 5)
    # current stop already above the trail -> unchanged
    ch = exits.plan_changes("X", pos(116, stop=114), rec(high=118), F, None)
    assert ch["stop"] == 114


def test_stop_stays_below_price():
    ch = exits.plan_changes("X", pos(101, stop=90), rec(R=1.0, high=101), {"atr": 0.1}, None)
    assert ch["stop"] < 101


def test_earnings_guard():
    tomorrow = "2026-12-02"   # the day after the fixed "today" below
    ch = exits.plan_changes("X", pos(106), rec(), F, tomorrow, today=dt.date(2026, 12, 1))  # a Tuesday
    assert ch["stop"] == 104 and "earnings" in ch["reasons"][0]
    ch = exits.plan_changes("X", pos(98), rec(), F, tomorrow, today=dt.date(2026, 12, 1))   # losing: no guard
    assert ch["stop"] == 90


def test_let_winners_run():
    ch = exits.plan_changes("X", pos(118), rec(high=118), F, None)
    assert ch["target"] == 130
    weak = dict(F, sma20=120)
    assert exits.plan_changes("X", pos(118), rec(high=118), weak, None)["target"] == 120


def test_dead_money_flag():
    old = (dt.date.today() - dt.timedelta(days=50)).isoformat()
    ch = exits.plan_changes("X", pos(101), rec(first_seen=old), F, None)
    assert ch["flags"] and "dead money" in ch["flags"][0]


@pytest.fixture
def b():
    config.DATA_DIR = tempfile.mkdtemp()
    return FakeBroker(n=5)


def test_run_rules_end_to_end(b):
    p0 = b.data["S001"][-1]["c"]
    o = trading.place(b, {"symbol": "S001", "qty": 10, "limit": p0, "stop": p0 * 0.95, "target": p0 * 1.2})["order"]
    exits.remember_plan("S001", {"plan": None, "thesis": "Strong trend", "horizon": "3-8 weeks"})
    b.fill(o["id"])
    feats = {"S001": {"atr": p0 * 0.01, "sma20": p0, "sma50": p0 * 0.95, "rsi": 60}}
    assert exits.run_rules(b, feats.get, {}) == []                    # first look: records R
    assert exits.load()["S001"]["R"] == pytest.approx(p0 * 0.05, rel=1e-3)
    b.pos["S001"]["price"] = p0 * 1.06                                  # +1.2R: no breakeven move (off)
    assert exits.run_rules(b, feats.get, {}) == []
    b.pos["S001"]["price"] = p0 * 1.08                                  # +1.6R: trailing stop starts
    assert exits.run_rules(b, feats.get, {}) == ["S001"]
    pos = trading.portfolio(b)["positions"][0]
    assert pos["stop"]["price"] == pytest.approx(p0 * 1.055, abs=0.02)
    assert exits.load()["S001"]["last_note"]["text"].startswith("Rules: up")
    # turned off -> untouched
    exits.set_auto("S001", False)
    b.pos["S001"]["price"] = p0 * 1.15
    assert exits.run_rules(b, feats.get, {}) == []


def test_ai_review_actions_and_guardrails(b):
    syms = ["S001", "S002", "S003"]
    for s in syms:
        p0 = b.data[s][-1]["c"]
        o = trading.place(b, {"symbol": s, "qty": 5, "limit": p0, "stop": p0 * 0.9, "target": p0 * 1.2})["order"]
        b.fill(o["id"])
    pr = {s: b.data[s][-1]["c"] for s in syms}

    def runner(system, user, max_tokens=3000, model=None, **k):
        d = json.loads(user.split("\n", 1)[1])
        items = d["positions"]
        assert d["account_mode"] == "paper" and "sunk cost" in system
        assert {i["symbol"] for i in items} == set(syms)
        assert all(i["research"]["ok"] for i in items)
        return json.dumps({"positions": [
            {"symbol": "S001", "action": "tighten_stop", "new_stop": pr["S001"] * 0.97, "reason": "lock in"},
            {"symbol": "S002", "action": "tighten_stop", "new_stop": pr["S002"] * 0.5, "reason": "lower?!"},
            {"symbol": "S003", "action": "exit", "reason": "thesis broken"},
            {"symbol": "ZZZ", "action": "exit", "reason": "not held"}]}), {}

    class FH:
        def company_news(self, s):
            return [{"headline": "news"}]
    res = exits.ai_review(b, lambda s: {"atr": 1.0}, {}, FH(), runner=runner,
                          research_fn=lambda ps: {p["symbol"]: {"ok": True} for p in ps})
    assert ("S003", "sold") in res["actions"] and ("S001", "tighten_stop") in res["actions"]
    held = {p["symbol"]: p for p in trading.portfolio(b)["positions"]}
    assert "S003" not in held
    assert held["S001"]["stop"]["price"] == trading.px(pr["S001"] * 0.97)
    assert held["S002"]["stop"]["price"] == trading.px(pr["S002"] * 0.9)       # lowering rejected
    assert "rejected" in exits.load()["S002"]["last_note"]["text"]


def test_horizon_days():
    assert exits.horizon_days("3-8 weeks") == 56 and exits.horizon_days("2-3 months") == 90
    assert exits.horizon_days(None) == 42


def test_watch_trigger_memory_and_after_close_check():
    import datetime as dt
    import tempfile
    from app import config, exits
    config.DATA_DIR = tempfile.mkdtemp()
    exits.save({"AAA": {"auto": True}, "BBB": {"auto": True}})
    exits._remember_review("AAA", {"reason": "hold", "watch": "close below $46.50", "watch_below": 46.5,
                                   "key_risk": "beta"}, "hold", 48.0)
    exits._remember_review("BBB", {"reason": "hold", "watch": "new high by Dec 24", "watch_above": 82,
                                   "watch_by": "2026-12-24"}, "hold", 80.0)
    d = exits.load()
    assert d["AAA"]["last_review"]["watch"]["below"] == 46.5 and d["BBB"]["watch"]["by"] == "2026-12-24"
    pos = [{"symbol": "AAA", "price": 47.0}, {"symbol": "BBB", "price": 80.5}]
    assert exits.check_watch(pos, dt.date(2026, 12, 10)) == []
    pos = [{"symbol": "AAA", "price": 46.0}, {"symbol": "BBB", "price": 81.0}]
    hits = exits.check_watch(pos, dt.date(2026, 12, 24))
    assert {h[0] for h in hits} == {"AAA", "BBB"}
    assert exits.check_watch(pos, dt.date(2026, 12, 28)) == []          # alerts only once
    d = exits.load()
    assert d["AAA"]["watch_hit"] and "Watch trigger hit" in d["AAA"]["last_note"]["text"]
    # a fresh review clears the hit and sets a new trigger; an instant trigger is ignored
    exits._remember_review("AAA", {"reason": "r", "watch_below": 47.0}, "hold", 46.0)
    d = exits.load()
    assert "watch_hit" not in d["AAA"] and d["AAA"]["watch"]["below"] is None


def test_ai_stop_floor():
    from app import exits, config
    config.MIN_STOP_ATR = 1.5
    ns, note = exits._stop_floor(48.8, 49.23, 1.4)          # only 0.3 ATR below price: too tight
    assert ns == round(49.23 - 2.1, 2) and "Rule" in note
    ns, note = exits._stop_floor(46.70, 49.23, 1.4)          # 1.8 ATR below: allowed
    assert ns == 46.70 and note == ""


def test_horizon_days_ignores_dates():
    from app import exits
    assert exits.horizon_days("2-6 weeks (exit before 2027-02-11 earnings)") == 42
    assert exits.horizon_days("3-8 weeks") == 56
    assert exits.horizon_days("10 days") == 10
    assert exits.horizon_days("1-2 months") == 60
    assert exits.horizon_days("until earnings 2027-02-11") == 42
    assert exits.horizon_days(None) == 42
