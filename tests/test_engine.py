import os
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
