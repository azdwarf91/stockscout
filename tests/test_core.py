import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

from app import config, scorecard, sizing, trading  # noqa: E402


class Broker:
    """Tiny broker: cash, an SPY holding and one stock, instant fills for notional orders."""
    def __init__(self, cash=100.0, spy_value=200.0, open_=True):
        self.cash, self.spy, self.open_ = cash, spy_value, open_
        self.sent = []

    def account(self):
        return {"equity": str(self.cash + self.spy + 50), "last_equity": "0", "buying_power": str(self.cash),
                "cash": str(self.cash)}

    def positions(self):
        out = [{"symbol": "ABC", "qty": "1", "avg_entry_price": "50", "current_price": "50", "market_value": "50",
                "unrealized_pl": "0", "unrealized_plpc": "0", "change_today": "0"}]
        if self.spy:
            out.append({"symbol": "SPY", "qty": str(self.spy / 700), "avg_entry_price": "690", "current_price": "700",
                        "market_value": str(self.spy), "unrealized_pl": "2.9", "unrealized_plpc": "0.01",
                        "change_today": "0"})
        return out

    def open_orders(self):
        return []

    def clock(self):
        return {"is_open": self.open_}

    def submit_order(self, b):
        self.sent.append(b)
        amt = float(b["notional"])
        if b["side"] == "sell":
            self.spy -= amt
            self.cash += amt
        else:
            self.spy += amt
            self.cash -= amt
        return {"id": "x", "status": "filled"}


def setup_module(m):
    config.CORE_ENABLED, config.CORE_ETF = True, "SPY"


def test_portfolio_keeps_core_apart_and_counts_it_as_cash():
    pf = trading.portfolio(Broker())
    assert [p["symbol"] for p in pf["positions"]] == ["ABC"]
    assert pf["core"]["value"] == 200.0
    snap = sizing.account_snapshot(pf)
    assert snap["cash"] == 300.0                    # cash 100 + 200 parked in SPY


def test_ensure_cash_sells_just_enough():
    b = Broker(cash=100, spy_value=200)
    sold = trading.ensure_cash(b, 160)
    assert abs(sold - 96) < 1e-9          # 60 short + 35 to keep the 10% reserve as cash + 1 and b.sent[0]["side"] == "sell" and b.sent[0]["symbol"] == "SPY"
    assert trading.ensure_cash(b, 50) == 0.0           # enough buying power: nothing sold
    closed = Broker(cash=100, spy_value=200, open_=False)
    assert trading.ensure_cash(closed, 160) == 0.0     # can't sell while the market is closed


def test_core_is_not_a_trade_and_its_pnl_is_counted():
    fills = [
        {"id": "1", "order_id": "c1", "symbol": "SPY", "side": "buy", "qty": "0.3", "price": "700",
         "transaction_time": "2026-12-15T15:00:00Z"},
        {"id": "2", "order_id": "c2", "symbol": "SPY", "side": "sell", "qty": "0.1", "price": "710",
         "transaction_time": "2026-12-16T15:00:00Z"},
    ]
    assert scorecard.closed_trades(fills, {}, [], []) == []
    cp = scorecard.core_pnl(fills, 720)
    assert cp["realized"] == 1.0 and abs(cp["unrealized"] - 4.0) < 1e-6 and cp["total"] == 5.0


def test_core_buys_with_cash_of_armed_orders(monkeypatch):
    import app.engine as eng
    from app import config
    from tests.test_engine import make_engine
    e = make_engine()
    for k, v in {"CORE_ENABLED": True, "TRADING_ENABLED": True, "ALPACA_KEY_ID": "k"}.items():
        monkeypatch.setattr(config, k, v)
    pf = {"account": {"equity": 500, "cash": 300, "buying_power": 300}, "positions": [], "core": None,
          "pending": [{"symbol": "AXGN", "qty": "1", "limit_price": "61", "stop": {"price": 57}, "armed": True},
                      {"symbol": "SLDE", "qty": "2", "limit_price": "25", "stop": {"price": 23.5}}]}
    monkeypatch.setattr(eng.trading, "portfolio", lambda b: pf)
    bought = []
    monkeypatch.setattr(eng.trading, "core_trade", lambda b, side, d, why: bought.append(d))
    class B:
        def open_orders(self): return []
    e.alpaca = B()
    assert e.rebalance_core(True) == 199.0      # 300 − 50 (live SLDE order) − 50 reserve − 1; armed AXGN not held back


def test_drop_most_volatile_keeps_calmest_80_percent():
    from app import scoring
    rows = [{"symbol": f"S{i}", "f": {"atr_pct": i / 1000}} for i in range(100)]
    kept = scoring.drop_most_volatile(rows, 0.8)
    assert len(kept) == 80 and max(r["f"]["atr_pct"] for r in kept) <= 0.0792 + 1e-9
    assert [r["symbol"] for r in kept] == [f"S{i}" for i in range(80)]          # order kept
    assert scoring.drop_most_volatile(rows, 1.0) == rows                         # off switch
    assert scoring.drop_most_volatile(rows[:10], 0.8) == rows[:10]               # too few to judge
