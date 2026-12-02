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


def pytest_approx(x):
    import pytest
    return pytest.approx(x, rel=0.02)


def test_review_uses_same_data_and_guards():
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
