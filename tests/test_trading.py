import datetime as dt
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import pytest  # noqa: E402

from app import config, trading  # noqa: E402
from app.clients import BrokerError  # noqa: E402
from tests.fakes import FakeBroker  # noqa: E402


@pytest.fixture
def b():
    config.DATA_DIR = tempfile.mkdtemp()
    return FakeBroker(n=5)


def price(b, s="S001"):
    return b.data[s][-1]["c"]


def test_preview_and_bracket(b):
    p = price(b)
    pv = trading.preview(b, {"symbol": "s001", "qty": 10, "limit": p, "stop": p * 0.95, "target": p * 1.1})
    assert pv["ok"], pv
    o = pv["order"]
    assert o["order_class"] == "bracket" and o["time_in_force"] == "gtc"
    assert o["client_order_id"].startswith("ss-d-")
    assert pv["numbers"]["reward_risk"] == pytest.approx(2.0, abs=0.05)
    assert any("today only" in x for x in pv["info"])


def test_preview_errors_and_warnings(b):
    p = price(b)
    pv = trading.preview(b, {"symbol": "S001", "qty": 10, "limit": p, "stop": p * 1.01})
    assert not pv["ok"] and any("below the buy" in e for e in pv["errors"])
    pv = trading.preview(b, {"symbol": "S001", "qty": 100000, "limit": p})
    assert not pv["ok"] and any("buying power" in e for e in pv["errors"])
    pv = trading.preview(b, {"symbol": "S001", "qty": 1, "limit": p * 0.9})
    assert any("may not fill" in w for w in pv["warnings"]) and any("No stop" in w for w in pv["warnings"])
    pv = trading.preview(b, {"symbol": "S001", "qty": 1, "limit": p, "stop": p * 0.95},
                         {"plan": {"entry_low": p * 0.9, "entry_high": p * 0.95}, "earnings": dt.date.today().isoformat()})
    assert any("above the plan" in w for w in pv["warnings"]) and any("Earnings" in w for w in pv["warnings"])
    pv = trading.preview(b, {"symbol": "NOPE", "qty": 1, "limit": 10})
    assert not pv["ok"]
    pv = trading.preview(b, {"symbol": "S001", "qty": 1, "limit": p, "stop": p * 0.95, "use_stop_limit": True,
                             "stop_limit": p * 0.94, "entry": "gtc"})
    assert pv["order"]["stop_loss"]["limit_price"] and pv["order"]["client_order_id"].startswith("ss-g-")


def test_oto_and_simple(b):
    p = price(b)
    assert trading.preview(b, {"symbol": "S001", "qty": 1, "limit": p, "stop": p * 0.9})["order"]["order_class"] == "oto"
    o = trading.preview(b, {"symbol": "S001", "qty": 1, "limit": p})["order"]
    assert o["order_class"] == "simple" and o["time_in_force"] == "day"


def test_place_fill_edit_sell(b):
    p = price(b)
    r = trading.place(b, {"symbol": "S001", "qty": 10, "limit": p, "stop": p * 0.95, "target": p * 1.1})
    pf = trading.portfolio(b)
    assert len(pf["pending"]) == 1 and pf["pending"][0]["stop"] and pf["pending"][0]["target"]
    b.fill(r["order"]["id"])
    pf = trading.portfolio(b)
    pos = pf["positions"][0]
    assert pos["stop"] and pos["target"] and not pf["pending"] and not pf["other_orders"]
    assert any(o["status"] == "held" and o["type"] == "stop" for o in b.open_orders())
    # move stop in place (bracket legs can be replaced)
    res = trading.edit_exits(b, "S001", stop=p * 0.97, target=p * 1.12)
    assert res["method"] == "replaced"
    pos = trading.portfolio(b)["positions"][0]
    assert pos["stop"]["price"] == trading.px(p * 0.97) and pos["target"]["price"] == trading.px(p * 1.12)
    # switch to stop-limit -> recreate as OCO
    res = trading.edit_exits(b, "S001", stop=p * 0.97, stop_limit=p * 0.96, target=p * 1.12)
    assert res["method"] == "recreated" and b.submitted[-1]["order_class"] == "oco"
    # stop only
    trading.edit_exits(b, "S001", stop=p * 0.96)
    pos = trading.portfolio(b)["positions"][0]
    assert pos["stop"] and not pos["target"]
    with pytest.raises(BrokerError):
        trading.edit_exits(b, "S001", stop=p * 1.05)
    trading.sell_now(b, "S001")
    assert not trading.portfolio(b)["positions"]
    acts = [x["action"] for x in trading.read_log()]
    assert {"buy", "edit_exits", "sell_now"} <= set(acts)


def test_auto_cancel_day_entries(b):
    p = price(b)
    d = trading.place(b, {"symbol": "S001", "qty": 1, "limit": p * 0.9, "stop": p * 0.85})["order"]
    g = trading.place(b, {"symbol": "S002", "qty": 1, "limit": price(b, "S002") * 0.9, "entry": "gtc"})["order"]
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)
    done = trading.cancel_stale_day_entries(b, future)
    assert done == ["S001"]
    assert b.orders[d["id"]]["status"] == "canceled" and b.orders[g["id"]]["status"] == "new"
    # its held stop leg went with it
    assert not [o for o in b.open_orders() if o["symbol"] == "S001"]
    # orders created after the cutoff are left alone
    b.created_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
    d2 = trading.place(b, {"symbol": "S001", "qty": 1, "limit": p * 0.9})["order"]
    assert trading.cancel_stale_day_entries(b, future) == [] and b.orders[d2["id"]]["status"] == "new"


def test_engine_housekeeping(b):
    from app.engine import Engine
    from tests.fakes import FakeFinnhub, FakeSEC
    e = Engine(alpaca=b, finnhub=FakeFinnhub(b.syms), sec=FakeSEC())
    p = price(b)
    b.created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    d = trading.place(b, {"symbol": "S001", "qty": 1, "limit": p * 0.9})["order"]
    e.clock = {"is_open": True, "next_close": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)).isoformat()}
    e.trading_housekeeping(True)
    assert b.orders[d["id"]]["status"] == "new"
    e.meta["session_close"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat()
    e.trading_housekeeping(False)
    assert b.orders[d["id"]]["status"] == "canceled"


def test_bad_iex_ask_ignored(b):
    p = price(b, "S003")
    pv = trading.preview(b, {"symbol": "S003", "qty": 1, "limit": p * 1.01, "stop": p * 0.95})
    assert any("fill right away" in x for x in pv["info"]), pv
    assert any("spread" in w for w in pv["warnings"])


def test_merge_open_orders_real_shape():
    from app.clients import merge_open_orders
    flat = [{"id": "t1", "symbol": "PLMR", "type": "limit", "side": "sell", "status": "new"}]
    nested = [{"id": "p1", "symbol": "PLMR", "type": "limit", "side": "buy", "status": "filled",
               "legs": [{"id": "t1", "symbol": "PLMR", "type": "limit", "side": "sell", "status": "new"},
                        {"id": "s1", "symbol": "PLMR", "type": "stop", "side": "sell", "status": "held", "stop_price": "153.5"}]},
              {"id": "p0", "symbol": "XYZ", "side": "buy", "status": "canceled", "legs": None}]
    m = merge_open_orders(flat, nested)
    assert sorted(o["id"] for o in m) == ["s1", "t1"]
    ex = trading._exit_orders(m, "PLMR", include_held=True)
    assert ex["stop"]["price"] == 153.5 and ex["target"]


def test_pullback_order_tag_and_expiry(b):
    p = price(b)
    until = (dt.date.today() + dt.timedelta(days=3)).isoformat()
    pv = trading.preview(b, {"symbol": "S001", "qty": 2, "limit": p * 0.97, "stop": p * 0.92, "target": p * 1.1,
                             "entry": "wait", "expires": until})
    assert pv["ok"] and pv["order"]["client_order_id"].startswith("ss-w" + until.replace("-", ""))
    assert pv["order"]["time_in_force"] == "gtc" and any("Pullback order" in x for x in pv["info"])
    o = trading.place(b, {"symbol": "S001", "qty": 2, "limit": p * 0.97, "stop": p * 0.92, "target": p * 1.1,
                          "entry": "wait", "expires": until})["order"]
    w = trading.waiting_orders(b)
    assert w[0]["symbol"] == "S001" and w[0]["until"] == until and w[0]["stop"]
    assert trading.portfolio(b)["pending"][0]["wait_until"] == until
    assert trading.cancel_stale_day_entries(b, dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)) == []  # not a day order
    assert trading.cancel_expired_wait_orders(b, dt.date.fromisoformat(until)) == []          # still valid on its last day
    assert trading.cancel_expired_wait_orders(b, dt.date.fromisoformat(until) + dt.timedelta(days=1)) == ["S001"]
    assert b.orders[o["id"]]["status"] == "canceled"
    # bad expiry -> plain good-until-canceled
    pv = trading.preview(b, {"symbol": "S001", "qty": 1, "limit": p, "entry": "wait", "expires": "nope"})
    assert pv["order"]["client_order_id"].startswith("ss-g-")


def test_guardrails_stop_floor_and_min_reward_risk():
    from app import toppick, config
    config.MIN_REWARD_RISK, config.MIN_STOP_ATR = 1.8, 1.5
    # VCEL-like: AI stop only ~1 ATR below the buy price -> widened
    dec, plan, wl, notes = toppick.apply_guardrails(
        "wait", {"entry_low": 59.5, "entry_high": 61.41, "stop": 59.4, "target": 70.0}, 61.0, 2.2, 59.0)
    assert plan["stop"] == round(61.41 - 3.3, 2) and any("widened" in n for n in notes)
    # PGNY-like: buy_now at 1.5:1 -> wait with a pullback price where it reaches 1.8:1
    dec, plan, wl, notes = toppick.apply_guardrails(
        "buy_now", {"entry_low": 35.78, "entry_high": 36.60, "stop": 34.23, "target": 40.10}, 36.6, 1.0)
    assert dec == "wait" and wl and 34.23 < wl < 36.6
    assert abs((40.10 - wl) / (wl - 34.23) - 1.8) < 0.02
    # a good setup passes untouched
    dec, plan, wl, notes = toppick.apply_guardrails(
        "buy_now", {"entry_low": 98, "entry_high": 100, "stop": 94, "target": 112}, 100, 3.0)
    assert dec == "buy_now" and not notes and plan["stop"] == 94


def test_preview_warns_tight_stop_and_low_reward_risk():
    from app import trading, config
    from tests.fakes import FakeBroker
    config.MIN_REWARD_RISK, config.MIN_STOP_ATR = 1.8, 1.5
    b = FakeBroker()
    sym = next(iter(b.data))
    r = trading.preview(b, {"symbol": sym, "qty": 1, "limit": 36.60, "stop": 34.23, "target": 40.10},
                        {"atr": 2.0})
    w = " ".join(r["warnings"])
    assert "below Stock Scout's 1.8:1 minimum" in w and "normal daily range" in w


def test_partial_fills_of_one_stop_are_one_trade():
    from app import scorecard
    fills = [
        {"id": "b1", "order_id": "B", "symbol": "EXLS", "side": "buy", "qty": "2", "price": "46.14",
         "transaction_time": "2026-12-07T15:00:00Z"},
        {"id": "s1", "order_id": "S", "symbol": "EXLS", "side": "sell", "qty": "1", "price": "43.89",
         "transaction_time": "2026-12-14T18:00:00Z"},
        {"id": "s2", "order_id": "S", "symbol": "EXLS", "side": "sell", "qty": "1", "price": "43.87",
         "transaction_time": "2026-12-14T18:00:01Z"},
    ]
    t = scorecard.closed_trades(fills, {"S": {"type": "stop"}}, [], [])
    assert len(t) == 1 and t[0]["qty"] == 2 and t[0]["reason"] == "Stop"
    assert abs(t[0]["exit"] - 43.88) < 1e-9 and abs(t[0]["pnl"] - (43.88 - 46.14) * 2) < 0.01
    assert fills[1]["qty"] == "1"                     # the stored fills are not changed
