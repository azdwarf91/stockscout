import datetime as dt
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

from app import config, costs, tracker  # noqa: E402


def test_prices_and_totals(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(config, "AI_COST_BEFORE", 0.0)
    # yesterday's position review: ~9k in / 2.9k out on Sonnet = $0.047
    c = costs.price_of("claude-sonnet-5-5", {"input_tokens": 9000, "output_tokens": 2900})
    assert abs(c - 0.047) < 1e-6
    # Opus with 3 searches and cache reads
    c2 = costs.price_of("claude-opus-5-5", {"input_tokens": 20000, "output_tokens": 4000,
                                            "cache_read_input_tokens": 10000,
                                            "server_tool_use": {"web_search_requests": 3}})
    assert abs(c2 - (0.08 + 0.08 + 10000 * 4 * 0.05 / 1e6 + 0.03)) < 1e-9
    d1, d2 = dt.date(2026, 12, 9), dt.date(2026, 12, 10)
    costs.add("claude-sonnet-5-5", {"input_tokens": 9000, "output_tokens": 2900}, today=d1)
    costs.add("claude-opus-5-5", {"input_tokens": 20000, "output_tokens": 4000}, today=d2)
    s = costs.summary(start="2026-12-02", today=d2)
    assert s["calls"] == 2 and abs(s["total"] - (0.047 + 0.16)) < 1e-6
    assert s["today"] == 0.16 and not s["complete"]           # tracking began after the scorecard start
    monkeypatch.setattr(config, "AI_COST_BEFORE", 5.0)
    s = costs.summary(start="2026-12-02", today=d2)
    assert s["complete"] and abs(s["total"] - 5.207) < 1e-6


def test_env_prices(monkeypatch):
    monkeypatch.setenv("AI_PRICES", "sonnet:3/15")
    assert abs(costs.price_of("claude-sonnet-5-5", {"input_tokens": 1e6}) - 3.0) < 1e-9


def test_breakdown_by_conviction_and_market():
    recs = [
        {"symbol": "A", "date": "2026-12-03", "kind": "buy_now", "status": "done", "vs_spy": 0.02, "ret": 0.03, "r_mult": 0.5,
         "conviction": 4, "regime": "caution"},
        {"symbol": "B", "date": "2026-12-03", "kind": "wait", "status": "done", "vs_spy": -0.04, "ret": -0.03, "r_mult": -1.0,
         "conviction": 2, "regime": "caution"},
        {"symbol": "C", "date": "2026-12-03", "kind": "wait", "status": "waiting", "conviction": 2, "regime": "uptrend"},
        {"symbol": "D", "date": "2026-12-03", "kind": "wait", "status": "expired", "conviction": 2, "regime": "uptrend"},
        {"symbol": "E", "date": "2026-12-03", "kind": "ai_top10", "status": "open", "conviction": 5, "regime": "caution"},
    ]
    g = {x["label"]: x for x in tracker.breakdown(recs)}
    hi = g["Claude's buy calls (BUY NOW + filled WAIT), conviction 4-5"]
    lo = g["Claude's buy calls (BUY NOW + filled WAIT), conviction 2-3"]
    assert hi["done"] == 1 and hi["avg_r"] == 0.5
    assert lo["done"] == 1 and lo["running"] == 1 and lo["avg_r"] == -1.0      # the expired WAIT is left out
    assert g["Claude's buy calls in a market caution"]["done"] == 2
    assert g["AI top 10, conviction 4-5"]["running"] == 1
    assert "AI top 10 in a market uptrend" not in g
    assert "groups" in tracker.summary(recs)
