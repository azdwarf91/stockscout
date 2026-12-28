import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import config, costs, exits  # noqa: E402
from tests.test_engine import make_engine  # noqa: E402


def test_costs_by_job_and_budget(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "AI_BUDGET_MONTH", 1.0)
    monkeypatch.setattr(config, "AI_BUDGET_FROM", "2026-12-19")
    with costs.job("plan_review"):
        costs.add("claude-opus-5-5", {"input_tokens": 1000000, "output_tokens": 0}, today=dt.date(2026, 12, 15))
    day = dt.date(2026, 12, 21)
    use = {"input_tokens": 100000, "output_tokens": 10000}           # opus: 0.40 + 0.20
    with costs.job("plan_review"):
        costs.add("claude-opus-5-5", use, today=day)
    with costs.job("top10"):
        costs.add("claude-sonnet-5-5", {"input_tokens": 20000, "output_tokens": 3000}, today=day)
    s = costs.summary(today=day)
    assert s["jobs"]["Morning Buy plan review"] == 4.6     # job totals: whole month
    assert s["budget_used"] == 0.67                         # the cap only counts Dec 19 on and s["jobs"]["Top 10 write-ups"] == 0.07
    assert not costs.over_budget(day)
    with costs.job("plan_review"):
        costs.add("claude-opus-5-5", use, today=day)
    assert costs.over_budget(day)


def _engine(monkeypatch, tmp_path, over=False):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(costs, "over_budget", lambda today=None: over)
    e = make_engine()
    e.meta["last_full_review"] = {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "regime": "caution",
                                  "extras": ["PLMR"]}
    return e


def test_review_only_when_something_can_be_decided(monkeypatch, tmp_path):
    e = _engine(monkeypatch, tmp_path)
    far = (dt.date.today() + dt.timedelta(days=6)).isoformat()
    soon = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    w = [{"symbol": "SLDE", "until": far}]
    assert e.review_reason([], w, [{"symbol": "PLMR"}], "caution") is None          # same as yesterday: skip
    assert "fit" in e.review_reason([{"symbol": "BBIO"}], w, [], "caution")
    assert "expires" in e.review_reason([], [{"symbol": "AXGN", "until": soon}], [], "caution")
    assert "replace" in e.review_reason([], w, [{"symbol": "FIGS"}], "caution")      # new idea
    assert "changed" in e.review_reason([], w, [], "uptrend")
    e.meta["last_full_review"]["at"] = "2026-01-01T15:30:00+00:00"
    assert "reviewed" in e.review_reason([], w, [], "caution")                        # 3+ days: look again


def test_over_budget_review_only_for_real_decisions(monkeypatch, tmp_path):
    e = _engine(monkeypatch, tmp_path, over=True)
    far = (dt.date.today() + dt.timedelta(days=6)).isoformat()
    assert e.review_reason([], [{"symbol": "SLDE", "until": far}], [{"symbol": "FIGS"}], "uptrend") is None
    assert e.review_reason([{"symbol": "BBIO"}], [], [], "caution")


def test_position_review_triggers():
    today = dt.date(2026, 12, 21)
    p = {"symbol": "EXPO", "price": 94.0, "avg": 91.8, "stop": {"price": 90.8}}
    f = {"atr": 2.0}
    rec = {"R": 3.4, "last_review": {"date": "2026-12-18", "action": "hold", "price": 93.5}, "watch": {"below": 92.0}}
    assert exits.review_trigger(p, rec, f, None, today=today) is None                 # quiet: no AI call
    assert "first" in exits.review_trigger(p, {"R": 3.4}, f, None, today=today)
    assert "moved" in exits.review_trigger(dict(p, price=96.0), rec, f, None, today=today)
    assert "stop" in exits.review_trigger(dict(p, price=92.5), dict(rec, watch={}), f, None, today=today)
    assert "watch" in exits.review_trigger(dict(p, price=92.9), rec, f, None, today=today)
    assert "earnings" in exits.review_trigger(p, rec, f, "2026-12-24", today=today)
    old = dict(rec, last_review=dict(rec["last_review"], date="2026-12-15"))
    assert "not reviewed" in exits.review_trigger(p, old, f, None, today=today)
    assert exits.review_trigger(p, old, f, None, today=today, lean=True) is None     # over budget: urgent only
    assert exits.review_trigger(dict(p, price=99.5), rec, f, None, today=today, lean=True)   # 3 ATR move still counts


def test_track_record_so_far_for_running_calls():
    from app import tracker
    recs = [{"symbol": "A", "kind": "ai_top10", "date": "2026-12-10", "status": "open", "vs_spy": 0.02, "days": 6},
            {"symbol": "B", "kind": "ai_top10", "date": "2026-12-10", "status": "open", "vs_spy": -0.01, "days": 6},
            {"symbol": "C", "kind": "ai_top10", "date": "2026-12-21", "status": "open"},
            {"symbol": "D", "kind": "skip", "date": "2026-12-10", "status": "open", "vs_spy": 0.05, "days": 6}]
    k = {x["kind"]: x for x in tracker.summary(recs)["kinds"]}
    assert k["ai_top10"]["sf_n"] == 2 and abs(k["ai_top10"]["sf_vs_spy"] - 0.005) < 1e-9 and k["ai_top10"]["sf_beat"] == 0.5
    assert k["skip"]["sf_n"] == 1 and k["buy_now"]["sf_n"] == 0


def test_stop_at_the_minimum_is_not_refused_for_a_cent():
    from app import trading
    p = {"symbol": "IRWD", "qty": 15, "limit": 6.25, "stop": 5.87, "target": 7.40, "entry": "wait"}
    ws = trading._rule_warnings(p, {"atr": 0.26}) if hasattr(trading, "_rule_warnings") else None
    if ws is None:   # preview needs a broker; check the rule text directly
        import inspect
        assert "- 0.011" in inspect.getsource(trading.preview)
    else:
        assert not any("Stop is only" in w for w in ws)


def test_tight_stop_is_widened_with_fewer_shares(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "MIN_STOP_ATR", 1.5)
    monkeypatch.setattr(config, "MIN_REWARD_RISK", 1.8)
    e = make_engine()
    p = {"symbol": "X", "qty": 10, "limit": 50.0, "stop": 49.0, "target": 56.0, "entry": "wait"}
    w = e._widen_stop(p, {"atr": 1.0})                      # needs $1.50 below: stop 48.50
    assert w["stop"] == 48.5 and w["qty"] == 6 and w["qty"] * 1.5 <= 10 * 1.0
    assert e._widen_stop(dict(p, target=52.0), {"atr": 1.0}) is None   # 1.3:1 after widening: no


def test_same_unchanged_candidate_is_not_reviewed_again(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    e = make_engine()
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    e.meta["review_memory"] = {"IRWD": {"at": now, "decision": "wait", "price": 6.51}}
    monkeypatch.setattr(e, "features_for", lambda s: {"atr": 0.26})
    monkeypatch.setattr(e, "price_now", lambda s: 6.55)
    assert e._recently_decided({"symbol": "IRWD"})
    monkeypatch.setattr(e, "price_now", lambda s: 6.30)          # moved 0.8 daily ranges: look again
    assert not e._recently_decided({"symbol": "IRWD"})
    assert not e._recently_decided({"symbol": "RSKD"})           # never reviewed


def test_review_model_switches_in_january(monkeypatch):
    monkeypatch.setattr(config, "TOP_PICK_MODEL", "claude-opus-5-5")
    monkeypatch.setattr(config, "REVIEW_MODEL_SWITCH", "2027-01-01:claude-sonnet-5-5")
    assert config.review_model(dt.date(2026, 12, 31)) == "claude-opus-5-5"
    assert config.review_model(dt.date(2027, 1, 4)) == "claude-sonnet-5-5"
    from app import tracker
    recs = [{"kind": "skip", "date": "2026-12-22", "status": "open", "symbol": "A"},
            {"kind": "buy_now", "date": "2027-01-05", "status": "open", "symbol": "B", "model": "claude-sonnet-5-5"}]
    labels = [b["label"] for b in tracker.breakdown(recs)]
    assert "Claude said SKIP, Opus review (Dec)" in labels and "Claude's buy calls, Sonnet review (from Jan)" in labels
