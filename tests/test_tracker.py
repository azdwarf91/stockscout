import datetime as dt
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import config, tracker  # noqa: E402


def _bars(start, closes, lows=None, highs=None):
    out, d = [], start
    for i, c in enumerate(closes):
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        lo = lows[i] if lows else c * 0.99
        hi = highs[i] if highs else c * 1.01
        out.append({"t": d.isoformat() + "T05:00:00Z", "o": c, "h": hi, "l": lo, "c": c})
        d += dt.timedelta(days=1)
    return out


def test_record_dedupe_and_evaluate():
    config.DATA_DIR = tempfile.mkdtemp()
    d0 = dt.date(2026, 12, 1)
    n = tracker.record([{"symbol": "AAA", "kind": "buy_now", "price": 100, "stop": 95, "target": 110},
                        {"symbol": "BBB", "kind": "skip", "price": 50, "stop": 48},
                        {"symbol": "CCC", "kind": "wait", "price": 20, "wait_limit": 19, "wait_until": "2026-12-04",
                         "stop": 18},
                        {"symbol": "DDD", "kind": "wait", "price": 30},              # no price to wait for
                        {"symbol": "AAA", "kind": "buy_now", "price": 101}],         # duplicate
                       today=d0, spy_price=600)
    assert n == 3
    assert tracker.record([{"symbol": "AAA", "kind": "buy_now", "price": 102}], today=d0 + dt.timedelta(days=3)) == 0
    assert tracker.record([{"symbol": "AAA", "kind": "buy_now", "price": 102}], today=d0 + dt.timedelta(days=8)) == 1

    recs = tracker.load()
    closes_up = [100 + i for i in range(30)]
    bars = {"AAA": _bars(d0, closes_up), "BBB": _bars(d0, [50 - 0.5 * i for i in range(30)]),
            "CCC": _bars(d0, [20, 19.5, 18.9] + [21] * 27, lows=[19.8, 19.4, 18.8] + [20.5] * 27),
            "SPY": _bars(d0, [600 + i for i in range(30)])}
    tracker.evaluate(recs, bars, today=d0 + dt.timedelta(days=45))
    by = {(r["symbol"], r["date"]): r for r in recs}
    a = by[("AAA", "2026-12-01")]
    assert a["status"] == "done" and a["plan_exit"] == "target" and abs(a["r_mult"] - 2.0) < 0.3
    assert a["ret"] > 0.15 and a["vs_spy"] > 0
    b = by[("BBB", "2026-12-01")]
    assert b["status"] == "done" and b["plan_exit"] == "stop" and b["r_mult"] < 0 and b["vs_spy"] < 0
    c = by[("CCC", "2026-12-01")]
    assert c["status"] == "done" and c["entry"] == 18.9 and c["entry_date"] == "2026-12-03"
    s = tracker.summary(recs)
    k = {x["kind"]: x for x in s["kinds"]}
    assert k["buy_now"]["done"] == 2 and k["buy_now"]["beat"] == 1 and k["skip"]["beat"] == 0
    assert s["recent"] and s["since"] == "2026-12-01"


def test_wait_expires_without_fill():
    config.DATA_DIR = tempfile.mkdtemp()
    d0 = dt.date(2026, 12, 1)
    tracker.record([{"symbol": "EEE", "kind": "wait", "price": 20, "wait_limit": 15, "wait_until": "2026-12-03"}], today=d0)
    recs = tracker.load()
    tracker.evaluate(recs, {"EEE": _bars(d0, [20] * 10), "SPY": _bars(d0, [600] * 10)}, today=dt.date(2026, 12, 10))
    assert recs[0]["status"] == "expired"
    assert tracker.summary(recs)["kinds"][1]["expired"] == 1
