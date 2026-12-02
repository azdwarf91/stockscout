import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402

from app import alerts, config, exits, scorecard, scoring, trading  # noqa: E402
from tests.fakes import FakeBroker  # noqa: E402


@pytest.fixture
def b():
    config.DATA_DIR = tempfile.mkdtemp()
    return FakeBroker(n=8)


def buy(b, s, qty=10, stop=0.9, target=1.2):
    p0 = b.data[s][-1]["c"]
    o = trading.place(b, {"symbol": s, "qty": qty, "limit": p0, "stop": p0 * stop, "target": p0 * target})["order"]
    b.fill(o["id"])
    exits.track(trading.portfolio(b)["positions"])
    return p0


def leg(b, s, kind):
    return next(o for o in b.orders.values() if o["symbol"] == s and o["side"] == "sell"
                and o["status"] in ("new", "held") and (o["type"] == "limit") == (kind == "target"))


def test_closed_trades_reasons_and_stats(b):
    p1 = buy(b, "S001")
    b.trigger(leg(b, "S001", "stop")["id"], p1 * 0.9)                 # stop hit: -1R
    p2 = buy(b, "S002")
    b.trigger(leg(b, "S002", "target")["id"], p2 * 1.2)               # target: +2R
    p3 = buy(b, "S003")
    trading.sell_now(b, "S003")                                       # you sold
    trading.log_event("swap_sell", "S004", {"to": "S005"})            # (no fill; ignored)
    exits.track(trading.portfolio(b)["positions"])                    # archive closed records (R)
    sc = scorecard.build(b, lambda start: (500.0, 525.0), lambda s: b.data[s][-1]["c"])
    by = {t["symbol"]: t for t in sc["trades"]}
    assert by["S001"]["reason"] == "Stop" and by["S001"]["r_mult"] == pytest.approx(-1, abs=0.02)
    assert by["S002"]["reason"] == "Target" and by["S002"]["r_mult"] == pytest.approx(2, abs=0.02)
    assert by["S003"]["reason"] == "You sold"
    st = sc["stats"]
    assert st["count"] == 3 and st["wins"] == 1
    vs = sc["vs_spy"]
    assert vs["spy_return"] == pytest.approx(0.05) and vs["account_start"] == 10000.0
    json.dumps(sc, allow_nan=False)


def test_ai_sell_hindsight(b):
    p0 = buy(b, "S001")
    b.pos["S001"]["price"] = p0 * 0.95

    def runner(system, user, **k):
        return json.dumps({"positions": [{"symbol": "S001", "action": "exit", "reason": "thesis broken"}]}), {}

    class FH:
        def company_news(self, s):
            return []
    exits.ai_review(b, lambda s: {"atr": 1.0}, {}, FH(), runner=runner)
    sc = scorecard.build(b, lambda start: (None, None), lambda s: p0 * 0.9)     # kept falling after the sale
    t = sc["trades"][0]
    assert t["reason"] == "AI sold"
    d = sc["ai_decisions"][0]
    assert d["kind"] == "AI sell" and d["effect"] > 0                         # selling saved money


def test_alert_headers_and_email_fallback(b):
    config.ALERT_EMAIL = "me@example.com"
    config.SITE_DOMAIN = "1-2-3-4.sslip.io"
    calls = []

    class R:
        def __init__(self, code): self.status_code, self.text = code, ""
    codes = [429, 200]

    def post(url, data, headers, timeout):
        calls.append((url, dict(headers)))
        return R(codes.pop(0) if codes else 200)
    alerts.send("Stop hit: sold KNSA", "details", priority="high", tags=["octagonal_sign"], email=True, transport=post)
    assert calls[0][1]["Email"] == "me@example.com" and calls[0][1]["Click"].endswith("sslip.io")
    assert "Email" not in calls[1][1]                        # email quota hit -> push still delivered
    assert calls[0][0].startswith("https://ntfy.sh/stockscout-")
    assert alerts.topic() == alerts.topic()                  # stable topic
    config.ALERT_EMAIL = ""
    alerts.send("x", "y", email=True, transport=post)
    assert "Email" not in calls[-1][1]


def test_regime_levels():
    up = {"price": 110, "sma50": 105, "sma200": 100}
    assert scoring.regime(up)["level"] == "uptrend"
    assert scoring.regime({"price": 102, "sma50": 105, "sma200": 100})["level"] == "caution"
    assert scoring.regime({"price": 95, "sma50": 98, "sma200": 100})["level"] == "downtrend"


def test_engine_fill_alerts_and_summary(b):
    from app.engine import Engine
    from tests.fakes import FakeFinnhub, FakeSEC
    config.ALPACA_KEY_ID = "k"
    e = Engine(alpaca=b, finnhub=FakeFinnhub(b.syms), sec=FakeSEC())
    e.clock = {"is_open": True, "next_close": "2030-01-01T21:00:00+00:00"}
    sent = []
    orig = alerts.send
    alerts.send = lambda title, message, **k: sent.append((title, k.get("email")))
    try:
        p0 = buy(b, "S001")                        # happened before alerts started: no alert
        e.trading_housekeeping(True)
        assert sent == []
        b.trigger(leg(b, "S001", "stop")["id"], p0 * 0.9)
        e.trading_housekeeping(True)
        assert sent and sent[0][0].startswith("Stop hit: sold 10 S001") and sent[0][1] is True
        e.state["spy"] = {"price": 500.0}
        e.meta["spy_base"] = {"start": b.fill_log[0]["transaction_time"][:10], "base": 480.0}
        e.daily_summary(["S007"])
        title, email = sent[-1]
        assert title == "Stock Scout daily summary" and email is True
    finally:
        alerts.send = orig


def test_email_refused_still_sends_push():
    config.ALERT_EMAIL = "me@example.com"
    config.NTFY_TOKEN = "tk_abc"
    alerts.STATUS.clear()
    calls = []

    class R:
        def __init__(self, code, body=""):
            self.status_code, self.text = code, body
        def json(self):
            return {"error": "invalid request: anonymous email sending is not allowed"}
    codes = [400, 200]

    def post(url, data, headers, timeout):
        calls.append(dict(headers))
        return R(codes.pop(0) if codes else 200)
    assert alerts.send("t", "m", email=True, transport=post) is True
    assert calls[0]["Email"] and calls[0]["Authorization"] == "Bearer tk_abc" and "Email" not in calls[1]
    assert "anonymous" in alerts.STATUS["email_error"]
    alerts.send("t2", "m2", email=True, transport=post)          # email now off: single call, no Email header
    assert len(calls) == 3 and "Email" not in calls[2]
    config.NTFY_TOKEN = ""
    alerts.STATUS.clear()
