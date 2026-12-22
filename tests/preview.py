"""Local preview with fake data: python3 -m tests.preview  -> http://127.0.0.1:8765 (me / test)"""
import os
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["ANTHROPIC_API_KEY"] = "fake"
os.environ["FINNHUB_API_KEY"] = "fake"
os.environ["SITE_PASSWORD"] = "test"

import uvicorn  # noqa: E402

from app import config, main, trading  # noqa: E402
from tests.test_engine import make_engine  # noqa: E402

config.TOP_PICK_TIMES_ET = ["00:00"]
b_cash_override = 500.0
config.ALPACA_KEY_ID = "fake"
e = make_engine()
main.engine = e
b = e.alpaca
p = b.data["S005"][-1]["c"]
o = trading.place(b, {"symbol": "S005", "qty": 12, "limit": p, "stop": p * 0.94, "target": p * 1.12})["order"]
b.fill(o["id"])
b.pos["S005"]["price"] = p * 1.08
config.POSITION_REVIEW_TIME_ET = "00:00"
import json as _j
from tests.fakes import fake_top_pick_runner as _tp


def _runner(system, user, max_tokens=3000, model=None, tools=None, return_meta=False, **k):
    if "Buy plan (prices" in user:
        d = _j.loads(user.split("\n", 1)[1])
        syms = [c["symbol"] for c in d["buy_plan"]]
        st = [{"symbol": syms[0], "decision": "buy_now", "conviction": 4, "headline": "Fresh breakout on raised guidance",
               "why_now": "Broke out of a 6-week base on 2x volume after raising guidance; still inside the buy zone with a tight stop under the breakout.",
               "bull_case": ["Guidance raised 8%", "Insiders bought $1.2M in November"], "bear_case": ["Consumer slowdown risk"],
               "invalidation": "Close back below the breakout level", "horizon": "3-8 weeks", "web_findings": "Confirmed the guidance raise; no negative news."}]
        if len(syms) > 1:
            st.append({"symbol": syms[1], "decision": "wait", "conviction": 3, "headline": "Good company, stretched entry",
                       "why_now": "Up 9% in 3 days and 6% above its 20-day average.", "wait_for": "a pullback toward the 20-day average",
                       "wait_limit": round(d["buy_plan"][1]["price"] * 0.97, 2), "wait_days": 3,
                       "bull_case": ["Strong trend"], "bear_case": ["Extended"], "invalidation": "Loses the 50-day"})
        if len(syms) > 2:
            st.append({"symbol": syms[2], "decision": "skip", "headline": "S-3 shelf filing: dilution risk"})
        return _j.dumps({"summary": "Market is cautious; one clean buy now, one to wait on, one skipped.", "stocks": st}), {}, \
            {"citations": [{"url": "https://example.com/news", "title": "Company raises guidance"}], "queries": ["x"]}
    if user.startswith("Data:"):
        d = _j.loads(user.split("\n", 1)[1])
        hs = d["holdings"]
        to = hs[1]["alternatives"][0]["symbol"]
        return _j.dumps({"summary": "S005 is working; S009 has stalled and a top-10 name offers a better setup from today.", "holdings": [
            {"symbol": hs[0]["holding"]["symbol"], "verdict": "keep", "confidence": 4,
             "reason": "Up 1.3R with the stop at breakeven; remaining reward:risk is modest but the trend score (88) is still top-decile."},
            {"symbol": hs[1]["holding"]["symbol"], "verdict": "swap", "swap_to": to, "confidence": 3,
             "reason": "S009 is flat after 3 weeks (+0.0R) with reward:risk 1.6:1 from here; the alternative scores higher with a fresh 2:1 plan.",
             "holding_outlook": "Drifting; no catalyst before earnings.",
             "candidate_edge": "Breakout near its 52-week high, reviewed thesis, stronger 3-month trend."}]}), {}
    if user.startswith("Positions:"):
        return _j.dumps({"positions": [{"symbol": "S005", "action": "change_target", "new_target": p * 1.2,
                                        "reason": "Trend intact and earnings beat; giving it more room to run."}]}), {}
    return _tp()(system, user, max_tokens, model, tools, return_meta)


e.claude_runner = _runner
o9 = trading.place(b, {"symbol": "S009", "qty": 8, "limit": b.data["S009"][-1]["c"], "stop": b.data["S009"][-1]["c"] * 0.93,
                        "target": b.data["S009"][-1]["c"] * 1.12})["order"]
b.fill(o9["id"])
for sym, kind, mult in (("S011", "limit", 1.12), ("S012", "stop", 0.93)):
    px0 = b.data[sym][-1]["c"]
    oo = trading.place(b, {"symbol": sym, "qty": 4, "limit": px0, "stop": px0 * 0.93, "target": px0 * 1.12})["order"]
    b.fill(oo["id"])
    from app import exits as _ex
    _ex.track(trading.portfolio(b)["positions"])
    lg = next(x for x in b.orders.values() if x["symbol"] == sym and x["side"] == "sell" and x["type"] == kind
              and x["status"] in ("new", "held"))
    b.trigger(lg["id"], px0 * mult)
from app import alerts as _al, config as _cf
_al.requests.post = lambda *a, **k: type("R", (), {"status_code": 200, "text": ""})()
_cf.ALERT_EMAIL = "ryano2121@gmail.com"
trading.place(b, {"symbol": "S007", "qty": 5, "limit": b.data["S007"][-1]["c"] * 0.98,
                  "stop": b.data["S007"][-1]["c"] * 0.93, "target": b.data["S007"][-1]["c"] * 1.1})
uvicorn.run(main.app, host="127.0.0.1", port=8765, log_level="warning")
