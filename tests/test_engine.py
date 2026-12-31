import os
import datetime as dt_
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ANTHROPIC_API_KEY"] = "test"
os.environ["FINNHUB_API_KEY"] = "test"

from app import ai, clients, config, scoring  # noqa: E402
from app.engine import Engine  # noqa: E402
from tests.fakes import FakeBroker as FakeAlpaca, FakeFinnhub, FakeSEC, fake_claude_text, fake_top_pick_runner  # noqa: E402


def make_engine(is_open=True, decision="buy"):
    config.DATA_DIR = tempfile.mkdtemp()
    config.PAUSE_BUYS_IN_DOWNTREND = False      # the fake market is in a downtrend; tested separately
    fa = FakeAlpaca(is_open=is_open)
    ff = FakeFinnhub(fa.syms)

    def runner(shortlist, spy, enrich):
        orig = clients.claude
        clients.claude = lambda system, user, max_tokens=6000: (fake_claude_text(shortlist), {"input_tokens": 1})
        try:
            return ai.run(shortlist, spy, enrich)
        finally:
            clients.claude = orig
    return Engine(alpaca=fa, finnhub=ff, ai_runner=runner, sec=FakeSEC(),
                  claude_runner=fake_top_pick_runner(decision))


def test_full_cycle():
    e = make_engine()
    for _ in range(3):
        e.tick()
    s = e.get_state()
    assert "ETFX" not in e.universe                     # ETF filtered out
    assert s["picks_source"] == "ai", s["status"].get("errors")
    assert len(s["picks"]) == 10
    assert all(p["symbol"] != "FAKE" for p in s["picks"])
    for p in s["picks"]:
        pl = p["plan"]
        assert pl["stop"] < pl["entry_low"] <= pl["entry_high"] < pl["target"]
        assert p["thesis"]
    # sector cap
    from collections import Counter
    assert max(Counter(p["sector"] for p in s["picks"]).values()) <= config.MAX_PER_SECTOR
    # small caps excluded (mcap = 500 + i*300 -> S000, S001 are < $1B)
    assert not {"S000", "S001"} & {r["symbol"] for r in s["quant"]}
    assert s["spy"] and s["quant"]


def test_closed_market_quant_fallback_without_ai():
    os.environ["ANTHROPIC_API_KEY"] = ""
    config.ANTHROPIC_API_KEY = ""
    e = make_engine(is_open=False)
    e.tick()
    s = e.get_state()
    assert s["picks_source"] == "quant"
    assert len(s["picks"]) == 10 and "3 months" in s["picks"][0]["thesis"]
    config.ANTHROPIC_API_KEY = "test"


def test_levels_sane():
    f = {"price": 100, "atr": 3, "sma20": 97}
    lv = scoring.levels(f)
    assert lv["stop"] < lv["entry_low"] <= lv["entry_high"] < lv["target"]


def test_top_pick_buy_and_none():
    config.TOP_PICK_TIMES_ET = ["00:00"]          # slot already passed -> due now
    config.ALPACA_KEY_ID = ""                     # no trading account: classic single Top Pick
    e = make_engine()
    e.tick()
    s = e.get_state()
    tp = s["top_pick"]
    assert tp["decision"] == "buy", s["status"].get("errors")
    assert tp["symbol"] == s["picks"][1]["symbol"]
    assert tp["plan_source"] == "ai" and tp["sources"] and tp["runner_up"]
    assert tp["deep"]["insiders_90d"]["open_market_buys"] == 1
    assert tp["deep"]["earnings_surprises"] and tp["deep"]["sec_filings_45d"]
    assert "sector_etf" in tp["deep"]
    # slot is marked done: next tick does not re-run
    e.tick()
    assert e.get_state()["top_pick"]["at"] == tp["at"]
    # manual re-run with a "none" decision keeps history
    e.claude_runner = fake_top_pick_runner("none")
    e.force_top_pick = True
    e.tick()
    s2 = e.get_state()
    assert s2["top_pick"]["decision"] == "none" and s2["top_pick"]["slot"] == "manual"
    assert s2["top_pick_today"][-1]["symbol"] == tp["symbol"]
    import json; json.dumps(s2, allow_nan=False)


def test_top_pick_rejects_unknown_symbol():
    from app import toppick
    picks = [{"symbol": "AAA", "price": 10, "plan": {"entry_low": 9.5, "entry_high": 10, "stop": 9, "target": 11}}]
    def runner(*a, **k):
        return '{"decision":"buy","symbol":"ZZZ"}', {}, {}
    try:
        toppick.run(picks, {}, None, "", runner=runner)
        assert False
    except ValueError:
        pass


def test_claude_client_pause_turn_and_citations():
    import requests as rq
    calls = []
    responses = [
        {"stop_reason": "pause_turn", "usage": {"input_tokens": 10, "server_tool_use": {"web_search_requests": 2}},
         "content": [{"type": "text", "text": "Let me search."},
                     {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "KNSA news"}},
                     {"type": "web_search_tool_result", "tool_use_id": "s1", "content": []}]},
        {"stop_reason": "end_turn", "usage": {"input_tokens": 5, "server_tool_use": {"web_search_requests": 1}},
         "content": [{"type": "text", "text": "Found it.", "citations": [{"url": "https://x.com/a", "title": "A"}]},
                     {"type": "text", "text": '{"decision":"none"}'}]}]

    class R:
        status_code = 200
        def __init__(self, j): self._j = j
        def json(self): return self._j

    orig = rq.post
    rq.post = lambda url, headers, json, timeout: (calls.append(json), R(responses[len(calls) - 1]))[1]
    try:
        text, usage, meta = clients.claude("sys", "u", model="m", tools=[{"type": "t"}], return_meta=True)
    finally:
        rq.post = orig
    assert len(calls) == 2 and calls[1]["messages"][-1]["role"] == "assistant"
    assert text.endswith('{"decision":"none"}') and "Let me search" not in text
    assert usage["input_tokens"] == 15 and usage["server_tool_use"]["web_search_requests"] == 3
    assert meta["citations"][0]["url"] == "https://x.com/a" and meta["queries"] == ["KNSA news"]


def test_etf_backfill_after_upgrade():
    from app import toppick
    e = make_engine()
    e.tick()
    for etf in toppick.SECTOR_ETFS:
        e.history.pop(etf, None)
    e2 = Engine(alpaca=e.alpaca, finnhub=e.finnhub, ai_runner=e.ai_runner, sec=e.sec, claude_runner=e.claude_runner)
    e2.history = e.history
    e2.tick()
    assert all(x in e2.history for x in toppick.SECTOR_ETFS)


def test_busy_flags_cleared_on_restart():
    e = make_engine()
    e._status(swaps_running=True, review_running=True, ai_running=True, top_pick_running=True)
    e._publish(picks=[])                 # state saved while "running"
    e2 = Engine(alpaca=e.alpaca, finnhub=e.finnhub, sec=e.sec)
    st = e2.get_state()["status"]
    assert not any(st.get(k) for k in ("swaps_running", "review_running", "ai_running", "top_pick_running"))



def test_plan_review_reviews_affordable_stocks():
    config.MIN_REWARD_RISK = 1.0        # the fake plans are ~1.4:1 at the top of the zone; guardrails tested separately
    import json as _json
    from app import sizing, trading as _tr
    config.TOP_PICK_TIMES_ET = ["00:00"]
    config.ALPACA_KEY_ID = "k"
    e = make_engine()
    seen = {}

    def runner(system, user, max_tokens=8000, model=None, tools=None, return_meta=False):
        if "Buy plan (prices" in user:
            d = _json.loads(user.split("\n", 1)[1])
            syms = [c["symbol"] for c in d["buy_plan"]]
            assert "your_holdings" in d and isinstance(d["your_holdings"], list)
            assert "1.8:1" in system or "1:1" in system
            seen["syms"] = syms
            assert all("position" in c and c["deep"].get("insiders_90d") for c in d["buy_plan"])
            stocks = [{"symbol": syms[0], "decision": "buy_now", "headline": "Clean breakout", "why_now": "w",
                       "conviction": 4}]
            if len(syms) > 1:
                stocks.append({"symbol": syms[1], "decision": "skip", "headline": "Dilution filing"})
            if len(syms) > 2:
                stocks.append({"symbol": syms[2], "decision": "wait", "wait_for": "pullback to 20-day"})
            return "ok " + _json.dumps({"summary": "One clean buy.", "stocks": stocks}), {}, {"citations": [], "queries": []}
        return fake_top_pick_runner()(system, user, max_tokens, model, tools, return_meta)
    e.claude_runner = runner
    e.tick()
    st = e.get_state()
    rv = st["plan_review"]
    assert rv["stocks"] and seen["syms"]
    assert st["top_pick"]["decision"] == "buy" and st["top_pick"]["symbol"] == seen["syms"][0]
    pf = _tr.portfolio(e.alpaca)
    plan = sizing.buy_plan(pf, st, e.profiles)
    if len(seen["syms"]) > 1:
        assert seen["syms"][1] not in [i["symbol"] for i in plan["items"]]          # skipped by review
        assert any("review: skip" in s_["reason"] for s_ in plan["skipped"])
    assert plan["items"][0]["review"]["decision"] == "buy_now"
    import json as j2; j2.dumps(st, allow_nan=False)


def test_plan_review_no_room_skips_ai():
    config.TOP_PICK_TIMES_ET = ["00:00"]
    config.ALPACA_KEY_ID = "k"
    e = make_engine()
    e.alpaca.cash = 0.0
    calls = []
    e.claude_runner = lambda *a, **k: calls.append(1) or ("{}", {}, {})
    e.ai_runner = lambda shortlist, spy, enrich: {"market_note": "", "picks": [
        {"symbol": r["symbol"], "conviction": 3, "thesis": "t", "catalysts": [], "risks": [], "horizon": "",
         "plan": r["plan"], "plan_source": "default"} for r in shortlist[:10]], "usage": {}}
    e.tick()
    st = e.get_state()
    assert st["plan_review"]["stocks"] == [] and "no room" in st["plan_review"]["summary"]
    assert calls == []                                    # no Opus call when nothing fits


def test_wait_expiry_dates():
    from app import toppick
    tue = dt_.date(2026, 12, 1)
    assert toppick.wait_expiry_date(3, None, tue) == dt_.date(2026, 12, 4)            # Fri
    assert toppick.wait_expiry_date(5, None, tue) == dt_.date(2026, 12, 4)            # capped at 3 market days
    fri = dt_.date(2026, 12, 4)
    assert toppick.wait_expiry_date(3, None, fri) == dt_.date(2026, 12, 9)            # skips the weekend
    assert toppick.wait_expiry_date(3, "2026-12-08", fri) == dt_.date(2026, 12, 7)    # day before earnings


def test_plan_review_pullback_and_waiting_cancel():
    import json as _json
    from app import trading as _tr
    config.TOP_PICK_TIMES_ET = ["00:00"]
    config.ALPACA_KEY_ID = "k"
    e = make_engine()
    b = e.alpaca
    # an existing pullback order from "yesterday"
    p0 = b.data["S150"][-1]["c"]
    until = (dt_.date.today() + dt_.timedelta(days=4)).isoformat()
    _tr.place(b, {"symbol": "S150", "qty": 1, "limit": p0 * 0.97, "stop": p0 * 0.9, "target": p0 * 1.1,
                  "entry": "wait", "expires": until})
    seen = {}

    def runner(system, user, max_tokens=8000, model=None, tools=None, return_meta=False):
        if "Buy plan (prices" in user:
            d = _json.loads(user.split("\n", 1)[1])
            seen["waiting"] = [w["symbol"] for w in d["waiting_orders"]]
            c = d["buy_plan"][0]
            price = c["price"]
            return _json.dumps({"summary": "s", "stocks": [
                {"symbol": c["symbol"], "decision": "wait", "wait_for": "pullback", "wait_limit": round(price * 0.97, 2),
                 "wait_days": 3}],
                "waiting_orders": [{"symbol": "S150", "action": "cancel", "reason": "dilution filing"}]}), {}, {}
        return fake_top_pick_runner()(system, user, max_tokens, model, tools, return_meta)
    e.claude_runner = runner
    e.tick()
    st = e.get_state()
    assert seen["waiting"] == ["S150"]
    s0 = st["plan_review"]["stocks"][0]
    assert s0["decision"] == "wait" and s0["wait_limit"] and s0["wait_until"] > dt_.date.today().isoformat()
    assert not [o for o in b.open_orders() if o["symbol"] == "S150"]           # canceled by the review


def test_downtrend_pauses_buy_plan_and_alerts():
    from app import alerts as _al
    config.TOP_PICK_TIMES_ET = ["00:00"]
    config.ALPACA_KEY_ID = "k"
    e = make_engine()
    config.PAUSE_BUYS_IN_DOWNTREND = True
    sent = []
    orig = _al.send
    _al.send = lambda title, body, **k: sent.append(title)
    try:
        e.state["regime"] = {"level": "uptrend"}
        e.tick()
        st = e.get_state()
        assert st["regime"]["level"] == "downtrend"
        assert "downtrend" in st["plan_review"]["summary"] and st["top_pick"]["decision"] == "none"
        assert "Market downtrend: new buys paused" in sent
    finally:
        _al.send = orig
        config.PAUSE_BUYS_IN_DOWNTREND = False


def test_early_review_reason_on_sharp_drop():
    from app import trading as _tr
    from app.engine import ET as _ET
    e = make_engine()
    orig = _tr.portfolio
    try:
        _tr.portfolio = lambda b: {"positions": [{"symbol": "AAA", "day_pct": -0.062}, {"symbol": "BBB", "day_pct": -0.01}]}
        assert e._early_review_reason(dt_.datetime(2026, 12, 4, 9, 40, tzinfo=_ET)) is None   # too soon after open
        r = e._early_review_reason(dt_.datetime(2026, 12, 4, 10, 5, tzinfo=_ET))
        assert r == "AAA is down 6.2% today"
        _tr.portfolio = lambda b: {"positions": [{"symbol": "BBB", "day_pct": -0.02}]}
        assert e._early_review_reason(dt_.datetime(2026, 12, 4, 10, 5, tzinfo=_ET)) is None
    finally:
        _tr.portfolio = orig


def test_light_review_when_nothing_fits():
    """With no buy candidates but a waiting order, the review uses the cheaper model and fewer searches."""
    from app import toppick
    seen = {}
    orig = toppick.run_plan

    def spy_run_plan(items, *a, **k):
        seen["items"], seen["model"], seen["searches"] = items, k.get("model"), k.get("max_searches")
        return {"summary": "kept", "stocks": [], "waiting_decisions": [], "sources": [], "model": k.get("model")}
    config.SAVE_WHEN_FULL = True
    config.LIGHT_REVIEW_MODEL, config.LIGHT_REVIEW_SEARCHES = "cheap-model", 2
    toppick.run_plan = spy_run_plan
    try:
        e = make_engine()
        from app import sizing, trading
        o_bp, o_w, o_pf = sizing.buy_plan, trading.waiting_orders, trading.portfolio
        sizing.buy_plan = lambda *a, **k: {"items": [], "skipped": [], "free_cash": 5}
        trading.waiting_orders = lambda b: [{"symbol": "VCEL", "id": "x", "limit": 59.0}]
        trading.portfolio = lambda b: {"positions": [], "pending": [], "account": {"equity": 500, "cash": 5,
                                                                                   "buying_power": 5}, "mode": "paper"}
        try:
            e.run_plan_review("manual", e.get_state().get("picks") or [{"symbol": "VCEL"}], "2026-12-04")
        finally:
            sizing.buy_plan, trading.waiting_orders, trading.portfolio = o_bp, o_w, o_pf
        assert seen.get("items") == [] and seen["model"] == "cheap-model" and seen["searches"] == 2
    finally:
        toppick.run_plan = orig


def test_earnings_for_holdings_lookup_and_estimate():
    e = make_engine()
    assert e._earnings_for("FAR").endswith("(BMO)")                     # found further out
    est = e._earnings_for("ZZZ")                                         # not listed: estimated from the 8-K 2.02
    assert "estimated" in est and est[:10] > dt_.date.today().isoformat()
    dt_.date.fromisoformat(est[:10])


def test_review_weighs_waiting_order_cash():
    """With a waiting order holding the cash, the review also sees what that cash could buy, and a
    BUY NOW for such a stock only stands if the order is canceled."""
    from app import toppick, sizing, trading
    seen = {}

    def fake_run_plan(items, *a, **k):
        seen["syms"] = [(i["symbol"], i.get("only_if_cancel")) for i in items]
        return {"summary": "swap the order", "model": "m", "sources": [],
                "stocks": [{"symbol": "EXLS", "decision": "buy_now", "plan": {}, "headline": "better now"}],
                "waiting_decisions": [{"symbol": "VCEL", "action": "keep", "reason": "still fine"}]}

    def fake_plan(pf, st, prof):
        free = not any(o.get("id") == "w1" for o in pf.get("pending") or [])
        return {"items": [{"symbol": "EXLS", "entry": 46.2, "stop": 43.9, "target": 51.3}] if free else [],
                "skipped": [], "free_cash": 120 if free else 5}
    e = make_engine()
    orig = (toppick.run_plan, sizing.buy_plan, trading.waiting_orders, trading.portfolio, trading.cancel)
    toppick.run_plan, sizing.buy_plan = fake_run_plan, fake_plan
    trading.waiting_orders = lambda b: [{"symbol": "VCEL", "id": "w1", "limit": 59.0}]
    trading.portfolio = lambda b: {"positions": [], "pending": [{"id": "w1", "symbol": "VCEL"}],
                                   "account": {"equity": 500, "cash": 120, "buying_power": 120}, "mode": "paper"}
    trading.cancel = lambda b, i: None
    try:
        e.run_plan_review("manual", e.get_state().get("picks") or [{"symbol": "EXLS"}], "2026-12-07")
        assert seen["syms"] == [("EXLS", ["VCEL"])]
        st = e.get_state()["plan_review"]
        exls = next(x for x in st["stocks"] if x["symbol"] == "EXLS")
        assert exls["decision"] == "wait"          # order was kept, so EXLS can't be a buy today
    finally:
        toppick.run_plan, sizing.buy_plan, trading.waiting_orders, trading.portfolio, trading.cancel = orig


def test_parse_json_repairs_once():
    from app import clients
    bad = '{"positions": [{"symbol": "LTH", "reason": "a close below "the 20-day" average"}]}'
    calls = []

    def fixer(system, text, **k):
        calls.append(1)
        return ('{"positions": [{"symbol": "LTH", "reason": "a close below \\"the 20-day\\" average"}]}', {})
    data = clients.parse_json(bad, runner=fixer, model="m")
    assert data["positions"][0]["symbol"] == "LTH" and calls == [1]
    assert clients.parse_json('text {"a": 1} more')["a"] == 1      # good JSON: no repair call


def test_track_record_saves_features_at_call_time():
    from app import tracker
    e = make_engine()
    for _ in range(3):
        e.tick()
    recs = tracker.load()
    assert recs, "the AI run logs its top 10 and the screen's top 10"
    f = recs[0].get("features") or {}
    for k in ("rsi", "atr_pct", "r1m", "r3m", "off_high", "score"):
        assert k in f, k
    # review calls also get the latest earnings surprise and insider activity
    sym = recs[0]["symbol"]
    e._track([dict(symbol=sym, kind="skip", price=10.0)])
    sk = [r for r in tracker.load() if r["kind"] == "skip"][0]
    assert sk["features"]["eps_surprise_pct"] == 20.0 and sk["features"]["eps_beats_of_4"] == 1
    assert sk["features"]["insider_buys_90d"] == 1 and sk["features"]["insider_sells_90d"] == 1


def test_after_hours_uses_official_close():
    e = make_engine()
    snap = {"latestTrade": {"p": 45.95}, "dailyBar": {"c": 45.46, "t": "2026-12-09T05:00:00Z"},
            "prevDailyBar": {"c": 45.90}}
    e.clock = {"is_open": True}
    assert e._snap(snap)["price"] == 45.95
    e.clock = {"is_open": False}
    assert e._snap(snap)["price"] == 45.46                   # not the thin after-hours trade
    e.alpaca.snapshots = lambda syms: {"EXLS": snap}
    out = e._at_official_close([{"symbol": "EXLS", "price": 45.00}, {"symbol": "ZZZ", "price": 10.0}])
    assert out[0]["price"] == 45.46 and out[1]["price"] == 10.0


def test_downtrend_cancels_waiting_buys():
    from app import config
    e = make_engine()
    orders = [
        {"id": "1", "symbol": "GCT", "side": "buy", "client_order_id": "ss-w20261215-abc", "filled_qty": "0", "limit_price": "68"},
        {"id": "2", "symbol": "MGNI", "side": "buy", "client_order_id": "ss-w20261216-def", "filled_qty": "0", "limit_price": "29"},
        {"id": "3", "symbol": "EXLS", "side": "sell", "client_order_id": "x", "filled_qty": "0"},
        {"id": "4", "symbol": "ABC", "side": "buy", "client_order_id": "manual-1", "filled_qty": "0"},
    ]
    gone = []
    e.alpaca.open_orders = lambda: orders
    e.alpaca.cancel_order = lambda oid: gone.append(oid)
    sent = []
    import app.engine as eng
    orig = eng.alerts.send
    eng.alerts.send = lambda title, body, **k: sent.append((title, body))
    try:
        config.TRADING_ENABLED, config.PAUSE_BUYS_IN_DOWNTREND = True, True
        config.ALPACA_KEY_ID = config.ALPACA_KEY_ID or "test"
        e._regime_alert("caution", "downtrend")
    finally:
        eng.alerts.send = orig
    assert gone == ["1", "2"]                     # only Stock Scout's unfilled buys
    assert "GCT, MGNI" in sent[0][1]


def test_cut_off_reply_is_not_mistaken_for_an_inner_object():
    from app import clients
    cut = '{"market_note":"x","picks":[{"symbol":"AAA","conviction":3},{"symbol":"BBB","plan":{"stop":1}},{"symbol":"CC'
    calls = []
    def fixer(system, text, **k):
        calls.append(1)
        return ('{"picks":[{"symbol":"AAA"}]}', {})
    d = clients.parse_json(cut, runner=fixer, require="picks")
    assert calls and d["picks"][0]["symbol"] == "AAA"          # repaired, not {"stop":1}
    # a reply that parses fine needs no repair
    assert clients.parse_json('{"picks":[]}', runner=fixer, require="picks") == {"picks": []} and len(calls) == 1


def test_ai_is_told_which_stocks_the_account_can_hold():
    e = make_engine()
    seen = {}
    def runner(shortlist, spy, enrich):
        seen.update({r["symbol"]: r.get("fits_account") for r in shortlist})
        return {"market_note": "", "picks": []}
    e.ai_runner = runner
    for _ in range(3):
        e.tick()
    assert seen and all(isinstance(v, bool) for v in seen.values())
    from app import ai
    pk = ai.build_packet([dict(r, fits_account=False) for r in e.shortlist[:1]], None, {})
    assert pk["candidates"][0]["fits_account"] is False


def test_auto_place_only_reviewed_calls(monkeypatch):
    import app.engine as eng
    from app import config
    e = make_engine()
    monkeypatch.setattr(config, "AUTO_BUY", True)
    monkeypatch.setattr(config, "TRADING_ENABLED", True)
    monkeypatch.setattr(config, "ALPACA_KEY_ID", "k")
    monkeypatch.setattr(config, "TRADING_MODE", "paper")
    monkeypatch.setattr(config, "AUTO_BUY_MAX_PER_DAY", 3)
    monkeypatch.setattr(config, "ARM_ORDERS", False)
    items = [
        {"symbol": "AXGN", "shares": 1, "entry": 61.0, "stop": 57.58, "target": 70.74,
         "review": {"decision": "wait", "wait_limit": 61.0, "wait_until": "2026-12-21"}},
        {"symbol": "WMG", "shares": 1, "entry": 33.75, "stop": 31.61, "target": 36.74,
         "review": {"decision": "wait", "rule": True, "wait_limit": 33.44, "wait_until": "2026-12-17"}},
        {"symbol": "BAD", "shares": 1, "entry": 10.0, "stop": 9.9, "target": 10.1,
         "review": {"decision": "buy_now"}},
        {"symbol": "NOW", "shares": 2, "entry": 20.0, "stop": 18.0, "target": 25.0,
         "review": {"decision": "buy_now"}},
    ]
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: {"positions": [], "pending": []})
    monkeypatch.setattr(eng.sizing, "buy_plan", lambda pf, st, pr: {"items": items})
    def preview(b, p, ctx):
        warn = ["Reward:risk at $10.00 is 1.0:1, below Stock Scout's 1.8:1 minimum."] if p["symbol"] == "BAD" else []
        return {"ok": True, "errors": [], "warnings": warn + ["Market caution: be pickier"], "numbers": {"risk": 3.42}}
    placed = []
    monkeypatch.setattr(eng.trading, "preview", preview)
    monkeypatch.setattr(eng.trading, "place", lambda b, p, ctx: placed.append(p) or {"order": {"id": "x"}})
    monkeypatch.setattr(eng.exits, "remember_plan", lambda s, c: None)
    sent = []
    monkeypatch.setattr(eng.alerts, "send", lambda t, b, **k: sent.append(t))
    got = e.auto_place("2026-12-14")
    assert got == ["AXGN", "NOW"]                                   # not the rule-only WMG, not BAD
    assert placed[0]["entry"] == "wait" and placed[0]["limit"] == 61.0 and placed[0]["expires"] == "2026-12-21"
    assert placed[1]["entry"] == "day" and placed[1]["qty"] == 2
    assert "Order placed: AXGN" in sent and any("skipped" in t for t in sent)
    assert e.auto_place("2026-12-14") == []                          # not placed twice the same day
    monkeypatch.setattr(config, "TRADING_MODE", "LIVE")
    monkeypatch.setattr(config, "AUTO_BUY_LIVE", False)
    assert e.auto_place("2026-12-15") == []                          # never on a live account by default


def test_rebalance_core_parks_idle_cash(monkeypatch):
    import app.engine as eng
    from app import config
    e = make_engine()
    monkeypatch.setattr(config, "CORE_ENABLED", True)
    monkeypatch.setattr(config, "TRADING_ENABLED", True)
    monkeypatch.setattr(config, "ALPACA_KEY_ID", "k")
    monkeypatch.setattr(config, "CASH_RESERVE_PCT", 10)
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: {
        "account": {"equity": 500.0, "cash": 250.0, "buying_power": 120.0}, "positions": [],
        "pending": [{"qty": "2", "limit_price": "60", "filled_qty": "0", "stop": None}], "core": None})
    e.alpaca.open_orders = lambda: []
    bought = []
    monkeypatch.setattr(eng.trading, "core_trade", lambda b, side, amt, why: bought.append((side, amt)))
    assert e.rebalance_core(True) == 69.0                   # min(120, 250-120) - 50 reserve - 1
    assert bought == [("buy", 69.0)]
    assert e.rebalance_core(True) is None                   # once an hour at most
    assert e.rebalance_core(False) is None                  # never while closed


def test_pullback_orders_are_armed_then_sent(monkeypatch, tmp_path):
    import app.engine as eng
    from app import config, trading
    e = make_engine()
    for k, v in {"AUTO_BUY": True, "TRADING_ENABLED": True, "ALPACA_KEY_ID": "k", "TRADING_MODE": "paper",
                 "ARM_ORDERS": True, "ARM_PCT": 2.0, "DISARM_PCT": 4.0, "DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setattr(config, k, v)
    item = {"symbol": "AXGN", "shares": 1, "entry": 61.0, "stop": 57.58, "target": 70.74,
            "review": {"decision": "wait", "wait_limit": 61.0, "wait_until": "2026-12-21"}}
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: {"positions": [], "pending": []})
    monkeypatch.setattr(eng.sizing, "buy_plan", lambda pf, st, pr: {"items": [item]})
    monkeypatch.setattr(eng.trading, "preview", lambda b, p, c: {"ok": False, "errors": ["Cost $61.00 is more than your buying power $1.00."],
                                                                  "warnings": [], "numbers": {}})
    placed = []
    monkeypatch.setattr(eng.trading, "place", lambda b, p, c: placed.append(p) or {"order": {"id": "x"}})
    monkeypatch.setattr(eng.exits, "remember_plan", lambda s, c: None)
    monkeypatch.setattr(eng.alerts, "send", lambda *a, **k: None)
    price = {"AXGN": 65.0}
    monkeypatch.setattr(e, "price_now", lambda s: price.get(s))
    monkeypatch.setattr(e, "_room_for", lambda a: None)
    monkeypatch.setattr(e, "_stale_order", lambda *a: False)
    assert e.auto_place("2026-12-17") == ["AXGN"]
    assert placed == [] and trading.load_armed()[0]["limit"] == 61.0        # held, not sent: 6.6% away
    assert e.manage_armed(True) == {"sent": [], "rearmed": []}
    price["AXGN"] = 62.0                                                     # within 2% of $61
    assert e.manage_armed(True)["sent"] == ["AXGN"]
    assert placed[0]["limit"] == 61.0 and placed[0]["entry"] == "wait" and trading.load_armed() == []
    # a live pullback order that drifts 4%+ above its limit is pulled back and re-armed
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: {"positions": [], "pending": [
        {"id": "o9", "symbol": "VCEL", "client_order_id": "ss-w20261221-x", "qty": "2", "limit_price": "60",
         "stop": {"price": 56.5}, "target": {"price": 69}, "wait_until": "2026-12-21"}]})
    canceled = []
    monkeypatch.setattr(eng.trading, "cancel", lambda b, oid: canceled.append(oid))
    price["VCEL"] = 62.9
    assert e.manage_armed(True)["rearmed"] == ["VCEL"] and canceled == ["o9"]
    a = trading.load_armed()[0]
    assert a["symbol"] == "VCEL" and a["qty"] == 2 and a["stop"] == 56.5 and a["expires"] == "2026-12-21"


def test_armed_orders_show_as_pending_and_cancel(monkeypatch, tmp_path):
    from app import config, trading, sizing
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    trading.arm({"symbol": "SLDE", "qty": 2, "limit": 25.1, "stop": 23.6, "target": 28.5, "expires": "2026-12-24"})
    pend = trading._armed_as_pending()
    snap = sizing.account_snapshot({"account": {"equity": 480, "cash": 100}, "positions": [], "pending": pend})
    assert snap["pending_cost"] == 0 and snap["open_risk"] == 0                    # armed: reserves nothing
    assert snap["armed_cost"] == 50.2 and abs(snap["armed_risk"] - 3.0) < 1e-6
    trading.cancel(None, "armed-SLDE")
    assert trading.load_armed() == []
    trading.arm({"symbol": "OLD", "qty": 1, "limit": 10, "stop": 9, "target": 12, "expires": "2026-12-01"})
    class B:
        def open_orders(self): return []
    assert trading.cancel_expired_wait_orders(B(), __import__("datetime").date(2026, 12, 2)) == ["OLD"]


def _armed_engine(monkeypatch, tmp_path):
    import app.engine as eng
    from app import config
    e = make_engine()
    for k, v in {"TRADING_ENABLED": True, "ALPACA_KEY_ID": "k", "ARM_ORDERS": True, "ARM_PCT": 2.0,
                 "DISARM_PCT": 4.0, "HOLD_PCT": 3.0, "DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: {"positions": [], "pending": []})
    monkeypatch.setattr(eng.trading, "preview", lambda b, p, c: {"ok": True, "errors": [], "warnings": [], "numbers": {}})
    placed, sent_alerts = [], []
    monkeypatch.setattr(eng.trading, "place", lambda b, p, c: placed.append(p) or {"order": {"id": "x"}})
    monkeypatch.setattr(eng.alerts, "send", lambda title, *a, **k: sent_alerts.append(title))
    monkeypatch.setattr(e, "_room_for", lambda a: None)
    monkeypatch.setattr(e, "_stale_order", lambda *a: False)
    return e, placed, sent_alerts


def test_armed_order_canceled_when_price_is_below_stop(monkeypatch, tmp_path):
    from app import trading
    e, placed, al = _armed_engine(monkeypatch, tmp_path)
    trading.arm({"symbol": "SLDE", "qty": 2, "limit": 25.1, "stop": 23.6, "target": 28.5, "expires": "2026-12-24"})
    monkeypatch.setattr(e, "price_now", lambda s: 22.0)
    e.manage_armed(True)
    assert placed == [] and trading.load_armed() == [] and al == ["Pullback order canceled: SLDE"]


def test_deep_drop_is_held_until_the_review_keeps_it(monkeypatch, tmp_path):
    from app import trading
    e, placed, al = _armed_engine(monkeypatch, tmp_path)
    trading.arm({"symbol": "VCEL", "qty": 2, "limit": 60, "stop": 56.5, "target": 69, "expires": "2026-12-21"})
    monkeypatch.setattr(e, "price_now", lambda s: 57.5)          # 4.2% under the limit, above the stop
    e.manage_armed(True)
    e.manage_armed(True)
    assert placed == [] and al == ["Pullback order held: VCEL"]   # one alert, not sent
    w = [x for x in trading.waiting_orders(type("B", (), {"open_orders": lambda self: []})()) if x["symbol"] == "VCEL"][0]
    assert w["armed"] and "held" in w["note"]
    trading.update_armed("VCEL", cleared="2026-12-19T15:31:00+00:00")   # the morning review kept it
    e.manage_armed(True)
    assert placed and placed[0]["symbol"] == "VCEL" and trading.load_armed() == []


def test_missed_pullbacks_are_counted(monkeypatch, tmp_path):
    from app import trading
    e, placed, al = _armed_engine(monkeypatch, tmp_path)
    monkeypatch.setattr(e, "_save_json", lambda *a: None)
    trading.arm({"symbol": "AXGN", "qty": 1, "limit": 61, "stop": 57.58, "target": 70.74, "expires": "2026-12-21"})
    trading.arm({"symbol": "UPBD", "qty": 1, "limit": 29.6, "stop": 27.4, "target": 34.5, "expires": "2026-12-23"})
    class B:
        def snapshots(self, syms): return {"AXGN": {"dailyBar": {"l": 60.8, "c": 63}}, "UPBD": {"dailyBar": {"l": 31.0, "c": 31.7}}}
    e.alpaca = B()
    assert e.check_missed_pullbacks("2026-12-18") == ["AXGN"]
    assert e.meta["armed_missed"][0]["symbol"] == "AXGN" and e.meta["armed_missed"][0]["low"] == 60.8


def _swap_setup(monkeypatch, tmp_path, rr_target=75.0, reviewed=True):
    import app.engine as eng
    from app import config
    e = make_engine()
    for k, v in {"TRADING_ENABLED": True, "ALPACA_KEY_ID": "k", "TRADING_MODE": "paper", "AUTO_SWAP": True,
                 "AUTO_SWAP_MAX_PER_DAY": 1, "ARM_ORDERS": True, "ARM_PCT": 2.0, "DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setattr(config, k, v)
    e.clock = {"is_open": True}
    e.state["regime"] = {"level": "caution"}
    monkeypatch.setattr(e, "_save_json", lambda *a: None)
    pf = {"account": {"equity": 485, "cash": 100, "buying_power": 100}, "core": None, "pending": [],
          "positions": [{"symbol": "EXPO", "qty": "1", "value": 94.0, "avg": 91.8, "stop": {"price": 88.4}}]}
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: pf)
    monkeypatch.setattr(eng.sizing, "suggest", lambda snap, cand, **k: {"shares": 1})
    monkeypatch.setattr(eng.trading, "preview", lambda b, p, c: {"ok": True, "errors": [], "warnings": [], "numbers": {}})
    calls = []
    monkeypatch.setattr(eng.trading, "sell_now", lambda b, s: calls.append(("sell", s)))
    monkeypatch.setattr(eng.trading, "place", lambda b, p, c: calls.append(("buy", p["symbol"], p["entry"])))
    monkeypatch.setattr(eng.exits, "remember_plan", lambda s, c: None)
    monkeypatch.setattr(eng.alerts, "send", lambda *a, **k: None)
    class B:
        def positions(self): return []
    e.alpaca = B()
    monkeypatch.setattr(e, "price_now", lambda s: 66.0)
    h = {"symbol": "EXPO", "verdict": "swap", "swap_to": "AXGN", "confidence": 4, "reason": "better setup",
         "candidate_reviewed": reviewed, "swap_plan": {"limit": 66.0, "stop": 62.0, "target": rr_target, "is_pullback": False}}
    return e, calls, {"holdings": [h]}


def test_auto_swap_sells_then_buys(monkeypatch, tmp_path):
    e, calls, res = _swap_setup(monkeypatch, tmp_path)
    out = e.auto_swap(res)
    assert calls == [("sell", "EXPO"), ("buy", "AXGN", "day")] and out["EXPO"].startswith("done")
    assert e.auto_swap(res)["EXPO"].startswith("not done: daily limit")    # one a day


def test_auto_swap_sells_nothing_when_the_buy_breaks_a_rule(monkeypatch, tmp_path):
    e, calls, res = _swap_setup(monkeypatch, tmp_path, rr_target=68.0)       # 0.5:1
    assert e.auto_swap(res)["EXPO"].startswith("not done") and calls == []
    e, calls, res = _swap_setup(monkeypatch, tmp_path, reviewed=False)
    assert e.auto_swap(res)["EXPO"].startswith("not done") and calls == []



def test_armed_order_waits_for_room_and_stale_orders_are_dropped(monkeypatch, tmp_path):
    import app.engine as eng
    from app import config, trading
    e = make_engine()
    for k, v in {"TRADING_ENABLED": True, "ALPACA_KEY_ID": "k", "ARM_ORDERS": True, "ARM_PCT": 2.0,
                 "DISARM_PCT": 4.0, "HOLD_PCT": 3.0, "DATA_DIR": str(tmp_path), "MAX_TOTAL_RISK_PCT": 6,
                 "CASH_RESERVE_PCT": 10, "ARMED_RESERVE": False, "STALE_ATR": 2.0, "STALE_DAYS_LEFT": 2}.items():
        monkeypatch.setattr(config, k, v)
    pf = {"account": {"equity": 500, "cash": 100}, "core": {"value": 200}, "pending": [],
          "positions": [{"symbol": "EXPO", "qty": 1, "avg": 100.0, "stop": {"price": 76.0}}]}   # $24 of $30 used
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: dict(pf, pending=pf["pending"] + trading._armed_as_pending()))
    e.profiles = {"EXPO": {"sector": "Industrials"}, "DIS": {"sector": "Media"}, "SLDE": {"sector": "Insurance"}}
    trading.arm({"symbol": "DIS", "qty": 1, "limit": 129.5, "stop": 120.0, "target": 150, "expires": "2026-12-29"})
    assert "risk room" in e._room_for(trading.load_armed()[0])          # 9.50 more would pass 6%
    trading.arm({"symbol": "SLDE", "qty": 2, "limit": 25.1, "stop": 23.6, "target": 28.5, "expires": "2026-12-24"})
    assert e._room_for([a for a in trading.load_armed() if a["symbol"] == "SLDE"][0]) is None   # $3 fits
    monkeypatch.setattr(e, "features_for", lambda s: {"atr": 1.0})
    monkeypatch.setattr(e, "price_now", lambda s: 28.0)
    today = dt_.date(2026, 12, 22)
    assert e._stale_order("SLDE", 25.1, "2026-12-24", today)            # $2.90 above, 2 days left
    assert not e._stale_order("SLDE", 25.1, "2026-12-29", today)        # time left
    monkeypatch.setattr(e, "price_now", lambda s: 26.5)
    assert not e._stale_order("SLDE", 25.1, "2026-12-24", today)        # close enough


def test_auto_place_takes_another_pass_after_arming(monkeypatch, tmp_path):
    import app.engine as eng
    from app import config, trading
    e = make_engine()
    for k, v in {"AUTO_BUY": True, "TRADING_ENABLED": True, "ALPACA_KEY_ID": "k", "TRADING_MODE": "paper",
                 "ARM_ORDERS": True, "ARM_PCT": 2.0, "AUTO_BUY_MAX_PER_DAY": 3, "DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(e, "_save_json", lambda *a: None)
    rv = lambda lim: {"decision": "wait", "wait_limit": lim, "wait_until": "2027-01-04"}
    tenb = {"symbol": "TENB", "shares": 1, "entry": 58.0, "stop": 51.22, "target": 68.04, "review": rv(56.5)}
    cmbt = {"symbol": "CMBT", "shares": 3, "entry": 21.0, "stop": 19.88, "target": 23.67, "review": rv(20.95)}
    calls = []
    def plan(pf, st, pr):                    # CMBT only fits once TENB is armed (armed reserve nothing)
        calls.append(1)
        return {"items": [tenb] if not trading.load_armed() else [cmbt]}
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: {"positions": [], "pending": []})
    monkeypatch.setattr(eng.sizing, "buy_plan", plan)
    monkeypatch.setattr(eng.trading, "preview", lambda b, p, c: {"ok": True, "errors": [], "warnings": [], "numbers": {}})
    monkeypatch.setattr(eng.exits, "remember_plan", lambda s, c: None)
    monkeypatch.setattr(eng.alerts, "send", lambda *a, **k: None)
    monkeypatch.setattr(e, "price_now", lambda s: {"TENB": 59.3, "CMBT": 21.55}[s])
    assert e.auto_place("2026-12-29") == ["TENB", "CMBT"]
    assert e.meta["auto_buys"]["2026-12-29"] == ["TENB", "CMBT"] and len(calls) == 3


def test_auto_place_uses_the_reviews_buy_zone(monkeypatch, tmp_path):
    import app.engine as eng
    from app import config, trading
    e = make_engine()
    for k, v in {"AUTO_BUY": True, "TRADING_ENABLED": True, "ALPACA_KEY_ID": "k", "TRADING_MODE": "paper",
                 "ARM_ORDERS": True, "ARM_PCT": 2.0, "AUTO_BUY_MAX_PER_DAY": 3, "DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(e, "_save_json", lambda *a: None)
    tenb = {"symbol": "TENB", "shares": 1, "entry": 59.50, "entry_low": 57.50, "stop": 54.90, "target": 68.50,
            "review": {"decision": "wait", "wait_limit": 59.50, "wait_until": "2027-01-04"}}
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: {"positions": [], "pending": []})
    monkeypatch.setattr(eng.sizing, "buy_plan", lambda pf, st, pr: {"items": [] if trading.load_armed() else [tenb]})
    seen = []
    def preview(b, p, ctx):
        seen.append(ctx["plan"]["entry_high"])
        return {"ok": True, "errors": [], "warnings": [], "numbers": {}}
    monkeypatch.setattr(eng.trading, "preview", preview)
    monkeypatch.setattr(e, "_trade_context", lambda s: {"plan": {"entry_low": 55.42, "entry_high": 58.23}})
    monkeypatch.setattr(eng.exits, "remember_plan", lambda s, c: None)
    monkeypatch.setattr(eng.alerts, "send", lambda *a, **k: None)
    monkeypatch.setattr(e, "price_now", lambda s: 63.16)
    assert e.auto_place("2026-12-30") == ["TENB"] and seen == [59.50]


def test_stale_market_note():
    from app.engine import stale_market_note
    assert stale_market_note({"market_note": "SPY is in an uptrend", "market_note_regime": "uptrend"}, "downtrend")
    assert not stale_market_note({"market_note": "SPY is in an uptrend", "market_note_regime": "uptrend"}, "uptrend")
    assert stale_market_note({"market_note": "SPY is in an uptrend, above its averages"}, "downtrend")   # old note
    assert not stale_market_note({"market_note": "A downtrend: breakouts fail more often"}, "downtrend")
    assert not stale_market_note({"market_note": ""}, "downtrend")
