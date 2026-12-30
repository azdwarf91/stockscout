import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

from app import compare, config, swaps, trading  # noqa: E402
from tests.test_engine import make_engine  # noqa: E402


def setup():
    config.TOP_PICK_TIMES_ET = ["00:00"]
    e = make_engine()
    e.tick()
    b = e.alpaca
    st = e.get_state()
    pick_syms = [p["symbol"] for p in st["picks"]]
    # hold one top-10 stock and one stock from the wider screen
    other = next(r["symbol"] for r in e.scored_rows if r["symbol"] not in pick_syms)
    held = [pick_syms[0], other]
    for s in held:
        p0 = b.data[s][-1]["c"]
        o = trading.place(b, {"symbol": s, "qty": 2, "limit": p0, "stop": p0 * 0.9, "target": p0 * 1.15})["order"]
        b.fill(o["id"])
    return e, held, pick_syms


def test_compare_sets():
    e, held, picks = setup()
    sets = compare.build(e, trading.portfolio(e.alpaca)["positions"])
    assert [c["symbol"] for c in sets] == held
    for c in sets:
        h = c["holding"]
        assert h["source"] == "Held" and h["score"] is not None and h["rr_now"] == pytest_approx(1.5)
        syms = [a["symbol"] for a in c["candidates"]]
        assert not set(syms) & set(held)                        # never suggests what you own
        assert any(a["reviewed"] for a in c["candidates"])       # top-10 names
        peers = [a for a in c["candidates"] if a["source"] == "Same industry"]
        assert 0 < len(peers) <= 3 and all(p["sector"] == h["sector"] and not p["reviewed"] for p in peers)
        assert all(a.get("rr_now") for a in c["candidates"])


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _no_vol_filter(monkeypatch):
    """These tests check the swap logic; the volatility filter has its own test."""
    from app import config
    monkeypatch.setattr(config, "VOL_CUT_PCT", 1.0)


def pytest_approx(x):
    import pytest
    return pytest.approx(x, rel=0.02)


def test_review_uses_same_data_and_guards(monkeypatch):
    from app import config
    monkeypatch.setattr(config, "SWAP_MIN_DAYS_HELD", 0)
    e, held, picks = setup()
    seen = {}

    def runner(system, user, max_tokens=3000, model=None, **k):
        d = json.loads(user.split("\n", 1)[1])
        seen["d"] = d
        assert "sunk cost" in system
        r = d["holdings"][0]["holding"]["research"]
        assert r["earnings_surprises"] and r["insiders_90d"] and r["sec_filings_45d"] and r["analysts"]
        assert "text" not in (r["articles"][0] if r["articles"] else {})
        alts0 = [a["symbol"] for a in d["holdings"][0]["alternatives"]]
        return json.dumps({"summary": "One upgrade.", "holdings": [
            {"symbol": held[0], "verdict": "swap", "swap_to": alts0[0], "confidence": 4, "reason": "better rr"},
            {"symbol": held[1], "verdict": "swap", "swap_to": alts0[0], "confidence": 3, "reason": "dup"},
            {"symbol": "ZZZ", "verdict": "swap", "swap_to": alts0[1], "reason": "not held"}]}), {}
    res = swaps.review(e, runner=runner)
    v = {h["symbol"]: h for h in res["holdings"]}
    assert v[held[0]]["verdict"] == "swap" and v[held[0]]["candidate_reviewed"]
    assert v[held[1]]["verdict"] == "keep"                       # duplicate target rejected
    assert "ZZZ" not in v
    assert v[held[0]]["ai_input"]["holding"]["symbol"] == held[0]  # exactly what Claude saw is kept
    assert seen["d"]["holdings"][0]["holding"]["rr_now"]
    assert {p["symbol"] for p in trading.portfolio(e.alpaca)["positions"]} == set(held)   # nothing traded
    e._publish(swaps=res)
    sets = compare.build(e, trading.portfolio(e.alpaca)["positions"])
    assert sets[0]["ai"]["verdict"] == "swap"


def test_swap_candidates_must_be_affordable():
    from app import swaps, config
    config.CASH_RESERVE_PCT, config.MAX_TOTAL_RISK_PCT, config.RISK_PER_TRADE_PCT = 10, 6, 2
    snap = {"equity": 506.0, "cash": 177.0, "pending_cost": 118.0, "open_risk": 22.4}
    pos = {"symbol": "PGNY", "qty": 4, "avg": 36.57, "price": 37.39, "stop": {"price": 34.23}}
    cash, risk = swaps._swap_budget(pos, snap)
    assert 150 < cash < 160                     # 4 x 37.39 + ~8 free cash
    assert not swaps._affordable({"price": 1014.1, "stop": 954.8}, cash, risk)     # REGN: one share too big
    assert swaps._affordable({"price": 46.03, "stop": 43.30}, cash, risk)          # EXLS fits
    assert not swaps._affordable({"price": 120.0, "stop": 100.0}, cash, risk)      # fits cash, too much risk


def test_swap_target_must_pass_buy_rules():
    from app import swaps, config
    config.MIN_REWARD_RISK, config.MIN_STOP_ATR = 1.8, 1.5
    # EXLS-like at 46.78: 1.6:1 at today's price -> limit a little lower where it reaches 1.8:1
    c = {"symbol": "EXLS", "price": 46.78, "stop": 43.91, "target": 51.33, "atr_pct": 0.02}
    assert swaps._apply_buy_rules(c)
    assert 46.3 < c["buy_limit"] < 46.78 and c["rr_at_buy"] >= 1.79
    # far from passing (needs a >3% dip) -> not eligible
    c = {"symbol": "X", "price": 100, "stop": 95, "target": 100.5, "atr_pct": 0.02}
    assert not swaps._apply_buy_rules(c)
    # passes at today's price
    c = {"symbol": "Y", "price": 100, "stop": 95, "target": 112, "atr_pct": 0.02}
    assert swaps._apply_buy_rules(c) and c["buy_limit"] == 100


def test_just_sold_positions_are_left_out(tmp_path, monkeypatch):
    import datetime as dt
    import json
    from app import config, swaps
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    now = dt.datetime.now(dt.timezone.utc)
    old = now - dt.timedelta(hours=3)
    with open(tmp_path / "trades.jsonl", "w") as fh:
        for rec in [
            {"at": now.isoformat(), "action": "ai_exit", "symbol": "PCOR", "details": {"price": 75.67}},
            {"at": now.isoformat(), "action": "ai_exit", "symbol": "EXLS", "details": {"stop": [1, 2]}},
            {"at": old.isoformat(), "action": "sell_now", "symbol": "OLD", "details": {}},
            {"at": now.isoformat(), "action": "sell_now", "symbol": "ERR", "details": {}, "error": "x"},
        ]:
            fh.write(json.dumps(rec) + "\n")
    assert swaps._just_sold() == {"PCOR"}
