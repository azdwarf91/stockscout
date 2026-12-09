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


import app.config as _cfg


def setup_function(fn):
    _cfg.FILL_RISK_BUDGET = fn.__name__ in ("test_fill_plan_uses_risk_budget", "test_buy_plan_respects_existing_positions",
                                            "test_fill_mode_single_suggestion")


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


def test_buy_plan_fresh_500():
    from app import config
    config.FILL_RISK_BUDGET = False
    state = {"regime": {"level": "uptrend"},
             "top_pick": {"decision": "buy", "symbol": "OSW", "conviction": 4, "sector": "Consumer",
                          "plan": {"entry_low": 31.5, "entry_high": 32.5, "stop": 30.0, "target": 37.5}},
             "picks": [
                 {"symbol": "KNSA", "rank": 1, "conviction": 4, "sector": "Biotech",
                  "plan": {"entry_high": 101.75, "stop": 93.18, "target": 113.75}},
                 {"symbol": "OSW", "rank": 2, "conviction": 4, "sector": "Consumer",
                  "plan": {"entry_high": 32.5, "stop": 30.0, "target": 37.5}},
                 {"symbol": "CROX", "rank": 3, "conviction": 3, "sector": "Consumer",
                  "plan": {"entry_high": 40, "stop": 37, "target": 46}},
                 {"symbol": "IDXX", "rank": 4, "conviction": 3, "sector": "Health",
                  "plan": {"entry_high": 715, "stop": 668, "target": 781}},
                 {"symbol": "FLYW", "rank": 5, "conviction": 3, "sector": "Fin",
                  "plan": {"entry_high": 23.55, "stop": 21.21, "target": 26.81}},
                 {"symbol": "GDYN", "rank": 6, "conviction": 2, "sector": "Tech",
                  "plan": {"entry_high": 14.48, "stop": 12.88, "target": 16.0}}]}
    plan = sizing.buy_plan(pf(500, 500), state)
    syms = [i["symbol"] for i in plan["items"]]
    assert syms[0] == "OSW" and plan["items"][0]["label"] == "Top Pick"
    # OSW: 2% * 1.25 = 12.5 / 2.5 = 5 shares
    assert plan["items"][0]["shares"] == 5
    sk = {s["symbol"]: s["reason"] for s in plan["skipped"]}
    assert "CROX" in sk and "Consumer" in sk["CROX"]            # one per industry
    assert "1 share risks" in sk["IDXX"]                         # too expensive for the budget
    assert syms == ["OSW", "KNSA", "FLYW"]                       # 5 + 1 + 3 shares
    assert [i["shares"] for i in plan["items"]] == [5, 1, 3]
    assert "minimum" in sk["GDYN"]                               # only $14 of room left: skipped as too small
    total_risk = sum(i["risk"] for i in plan["items"])
    assert total_risk <= 30 + 1e-6 and plan["risk_after"] <= 30.01
    spent = sum(i["dollars"] for i in plan["items"])
    assert spent <= 450 + 1e-6 and plan["leftover_cash"] == pytest.approx(450 - spent, abs=0.01)


def test_buy_plan_respects_existing_positions():
    from app import config
    config.FILL_RISK_BUDGET = True
    state = {"picks": [{"symbol": "A", "rank": 1, "conviction": 4, "plan": {"entry_high": 20, "stop": 18, "target": 24}}]}
    full = pf(499, 68, [pos("KNSA", 1, 102.47, 102, 93.94), pos("PLMR", 2, 164.75, 164, 153.5)])
    plan = sizing.buy_plan(full, state)
    assert plan["items"] == [] and plan["risk_room"] == 0



def test_fill_plan_uses_risk_budget():
    from app import config
    config.FILL_RISK_BUDGET = True
    state = {"regime": {"level": "caution"}, "picks": [
        {"symbol": "FLYW", "rank": 6, "conviction": 3, "sector": "Fin", "plan": {"entry_low": 22.82, "entry_high": 23.73, "stop": 21.46, "target": 26.91}},
        {"symbol": "VCEL", "rank": 7, "conviction": 3, "sector": "Bio", "plan": {"entry_low": 60.29, "entry_high": 62.15, "stop": 57.49, "target": 68.67}},
        {"symbol": "LTH", "rank": 9, "conviction": 2, "sector": "Leisure", "plan": {"entry_low": 47.27, "entry_high": 48.45, "stop": 44.81, "target": 53.96}},
        {"symbol": "OSW", "rank": 10, "conviction": 2, "sector": "Consumer", "plan": {"entry_low": 31.9, "entry_high": 32.88, "stop": 30.43, "target": 36.31}},
        {"symbol": "IDXX", "rank": 11, "conviction": 3, "sector": "Health", "plan": {"entry_high": 715, "stop": 668, "target": 781}}]}
    plan = sizing.buy_plan(pf(500, 500), state)
    got = {i["symbol"]: i["shares"] for i in plan["items"]}
    assert got == {"FLYW": 4, "VCEL": 2, "LTH": 2, "OSW": 1}
    assert plan["risk_after"] <= 30 and plan["risk_after"] > 27
    assert all(i["risk"] <= 10 for i in plan["items"])
    assert all(i["dollars"] <= 175 for i in plan["items"])
    spent = sum(i["dollars"] for i in plan["items"])
    assert 330 < spent <= 450
    sk = {s["symbol"]: s["reason"] for s in plan["skipped"]}
    assert "IDXX" in sk
    config.FILL_RISK_BUDGET = True



def test_fill_mode_single_suggestion():
    snap = sizing.account_snapshot(pf(500, 500))
    s = sizing.suggest(snap, {"symbol": "FLYW", "entry": 23.73, "stop": 21.46, "conviction": 3}, "caution")
    assert s["shares"] == 4                       # $10 / $2.27, not shrunk by conviction/market


def test_buy_plan_paused_in_downtrend():
    from app import sizing, config
    pf = {"account": {"equity": 1000, "cash": 1000, "buying_power": 1000}, "positions": [], "pending": []}
    picks = [{"symbol": "AAA", "rank": 1, "plan": {"entry_low": 9.5, "entry_high": 10, "stop": 9, "target": 12},
              "conviction": 4, "sector": "Tech"}]
    st = {"picks": picks, "regime": {"level": "downtrend"}}
    config.PAUSE_BUYS_IN_DOWNTREND = True
    bp = sizing.buy_plan(pf, st)
    assert bp["paused"] and bp["items"] == [] and bp["skipped"][0]["reason"].startswith("market downtrend")
    st["regime"]["level"] = "caution"
    assert sizing.buy_plan(pf, st)["items"]
    config.PAUSE_BUYS_IN_DOWNTREND = False
    try:
        st["regime"]["level"] = "downtrend"
        assert not sizing.buy_plan(pf, st).get("paused")
    finally:
        config.PAUSE_BUYS_IN_DOWNTREND = True


def test_review_summary_shown_when_nothing_fits():
    from app import sizing, config
    config.PAUSE_BUYS_IN_DOWNTREND = True
    pf = {"account": {"equity": 500, "cash": 5, "buying_power": 5}, "positions": [], "pending": []}
    picks = [{"symbol": "AAA", "rank": 1, "plan": {"entry_low": 9.5, "entry_high": 10, "stop": 9, "target": 12},
              "conviction": 4, "sector": "Tech"}]
    st = {"picks": picks, "regime": {"level": "caution"},
          "plan_review": {"at": "2026-12-04T15:30:00+00:00", "date": sizing._today_et(),
                          "summary": "Kept the VCEL pullback order.", "stocks": []}}
    bp = sizing.buy_plan(pf, st)
    assert bp["items"] == [] and bp["review_summary"] == "Kept the VCEL pullback order."


def test_rule_check_before_review():
    from app import sizing, config
    config.MIN_REWARD_RISK, config.MIN_STOP_ATR = 1.8, 1.5
    # MGNI-like: 1.4:1 at the top of the zone -> WAIT with a pullback price, marked as a rule
    c = {"symbol": "MGNI", "price": 29.95, "atr_pct": 0.045, "earnings": None}
    plan = {"entry_low": 28.59, "entry_high": 29.95, "stop": 26.55, "target": 34.72}
    rv, newplan, why = sizing.rule_check(c, plan)
    assert rv and rv["decision"] == "wait" and rv["rule"] and 26.55 < rv["wait_limit"] < 29.95 and not why
    # a plan that passes is left alone
    rv, newplan, why = sizing.rule_check({"symbol": "OK", "price": 100, "atr_pct": 0.02},
                                         {"entry_low": 98, "entry_high": 100, "stop": 94, "target": 112})
    assert rv is None and why is None


def test_too_expensive_flag():
    from app import sizing, config
    config.RISK_PER_TRADE_PCT, config.MAX_POSITION_PCT = 2, 35
    snap = {"equity": 508.0}
    assert sizing.too_expensive(snap, {"entry_high": 1031.99, "stop": 966.75})   # REGN
    assert sizing.too_expensive(snap, {"entry_high": 379.76, "stop": 352.57})    # CBOE: $27 risk/share
    assert not sizing.too_expensive(snap, {"entry_high": 46.37, "stop": 43.30})


def test_cards_follow_buy_plan_rules():
    from app import sizing, config
    config.MIN_REWARD_RISK, config.MIN_STOP_ATR = 1.8, 1.5
    config.RISK_PER_TRADE_PCT, config.MAX_TOTAL_RISK_PCT, config.MAX_POSITION_PCT = 2, 6, 35
    good = {"entry_low": 9.5, "entry_high": 10, "stop": 9.4, "target": 11.5}          # 2.5:1, passes
    tight = {"entry_low": 44.31, "entry_high": 45.64, "stop": 42.31, "target": 50.30}  # 1.4:1 (G today)
    picks = [
        {"symbol": "G", "plan": tight, "price": 45.64, "atr_pct": 0.02, "sector": "Prof", "conviction": 3},
        {"symbol": "BOX", "plan": good, "price": 10, "atr_pct": 0.03, "sector": "Tech", "conviction": 3},
        {"symbol": "GCT", "plan": good, "price": 10, "atr_pct": 0.03, "sector": "Dist", "conviction": 3},
        {"symbol": "SKP", "plan": good, "price": 10, "atr_pct": 0.03, "sector": "Ins", "conviction": 3},
        {"symbol": "OK", "plan": good, "price": 10, "atr_pct": 0.03, "sector": "Food", "conviction": 3},
    ]
    state = {"regime": {"level": "caution"}, "picks": picks,
             "plan_review": {"date": sizing._today_et(), "stocks": [{"symbol": "SKP", "decision": "skip"}]}}
    acct = pf(500, 450, positions=[pos("PCOR", 1, 80, 80, 79)], pending=[{"symbol": "GCT", "qty": 1, "limit": 1}])
    res = sizing.suggest_all(acct, state, profiles={"PCOR": {"sector": "Tech"}})
    z = res["by_symbol"]
    assert z["G"]["shares"] == 0 and "pullback" in z["G"]["why_zero"] and z["G"]["wait_limit"] < 45.64
    assert z["BOX"]["shares"] == 0 and "PCOR" in z["BOX"]["why_zero"]
    assert z["GCT"]["shares"] == 0 and "waiting" in z["GCT"]["why_zero"]
    assert z["SKP"]["shares"] == 0 and "skip" in z["SKP"]["why_zero"]
    assert z["OK"]["shares"] > 0 and res["best_fit"] == "OK"


def test_card_for_a_stock_you_own():
    from app import sizing
    good = {"entry_low": 9.5, "entry_high": 10, "stop": 9.4, "target": 11.5}
    state = {"regime": {"level": "caution"},
             "picks": [{"symbol": "EXLS", "plan": good, "price": 10, "atr_pct": 0.03, "sector": "Prof", "conviction": 3}]}
    acct = pf(500, 450, positions=[pos("EXLS", 2, 10, 10, 9.4)])
    z = sizing.suggest_all(acct, state, profiles={"EXLS": {"sector": "Prof"}})["by_symbol"]["EXLS"]
    assert z["shares"] == 0 and "already own it" in z["why_zero"]
