"""Fake Alpaca/Finnhub/AI used for offline tests and local preview."""
import datetime as dt
import json
import random

import numpy as np

UTC = dt.timezone.utc
SECTORS = ["Technology", "Semiconductors", "Banking", "Pharmaceuticals", "Retail", "Energy", "Media", "Utilities"]


def _bars(seed, n=300, drift=0.0):
    rng = np.random.default_rng(seed)
    price = 20 + rng.random() * 200
    out, day = [], dt.date.today() - dt.timedelta(days=int(n * 1.45))
    for _ in range(n):
        day += dt.timedelta(days=1)
        while day.weekday() >= 5:
            day += dt.timedelta(days=1)
        ret = drift + rng.normal(0, 0.02)
        o = price
        price = max(1, price * (1 + ret))
        hi, lo = max(o, price) * (1 + abs(rng.normal(0, .008))), min(o, price) * (1 - abs(rng.normal(0, .008)))
        out.append({"t": day.isoformat() + "T04:00:00Z", "o": o, "h": hi, "l": lo, "c": price,
                    "v": float(rng.integers(300_000, 5_000_000))})
    return out


class FakeAlpaca:
    snapshot_feed = "delayed_sip"

    def __init__(self, n=300, is_open=True):
        self.syms = [f"S{i:03d}" for i in range(n)] + ["ETFX"]
        self.is_open = is_open
        self.data = {s: _bars(i, drift=(i % 7 - 3) * 0.0008) for i, s in enumerate(self.syms)}
        self.data["SPY"] = _bars(999, drift=0.0004)
        from app.toppick import SECTOR_ETFS
        for j, e in enumerate(SECTOR_ETFS):
            self.data[e] = _bars(500 + j, drift=0.0003)

    def clock(self):
        now = dt.datetime.now(UTC)
        return {"is_open": self.is_open, "next_close": (now + dt.timedelta(hours=3)).isoformat(),
                "next_open": (now + dt.timedelta(hours=18)).isoformat()}

    def assets(self):
        return [{"symbol": s, "name": f"{s} Corp" if s != "ETFX" else "Something ETF",
                 "exchange": "NASDAQ", "tradable": True} for s in self.syms]

    def daily_bars(self, symbols, start, end):
        return {s: self.data[s][:-1] for s in symbols if s in self.data}

    def snapshots(self, symbols):
        out = {}
        for s in symbols:
            b = self.data[s][-1]
            out[s] = {"latestTrade": {"p": b["c"]},
                      "dailyBar": dict(b, t=dt.date.today().isoformat() + "T04:00:00Z", v=b["v"] * 0.6),
                      "prevDailyBar": self.data[s][-2]}
        return out

    def news(self, symbols, days=7, limit=50, content=False):
        return [{"headline": f"{symbols[0]} wins a contract", "url": "https://example.com/n",
                 "source": "benzinga", "symbols": symbols[:1], "created_at": "2026-12-01T12:00:00Z",
                 "content": "<p>The company <b>won</b> a large contract &amp; raised guidance.</p>"}]


class FakeFinnhub:
    def __init__(self, syms):
        self.syms = syms

    def symbols(self):
        return [{"symbol": s, "type": "ETP" if s == "ETFX" else "Common Stock"} for s in self.syms]

    def profile(self, s):
        i = int(s[1:]) if s[1:].isdigit() else 0
        return {"marketCapitalization": 500 + i * 300, "finnhubIndustry": SECTORS[i % len(SECTORS)],
                "name": f"{s} Holdings Inc"}

    def metrics(self, s):
        return {"peTTM": 22.5, "revenueGrowthTTMYoy": 14.2}

    def recommendation(self, s):
        return {"period": "2026-11-01", "strongBuy": 5, "buy": 10, "hold": 4, "sell": 1, "strongSell": 0}

    def company_news(self, s, days=7):
        return [] if int(s[1:]) % 2 else [{"headline": f"{s} raises guidance", "url": "https://example.com/x",
                                           "source": "Reuters"}]

    def earnings_surprises(self, s):
        return [{"period": "2026-09-30", "actual": 1.2, "estimate": 1.0, "surprisePercent": 20.0},
                {"period": "2026-06-30", "actual": 0.9, "estimate": 1.0, "surprisePercent": -10.0}]

    def insider_transactions(self, s, days=90):
        return [{"name": "CEO", "change": 10000, "transactionPrice": 50.0, "transactionCode": "P", "transactionDate": "2026-11-20"},
                {"name": "CFO", "change": -5000, "transactionPrice": 52.0, "transactionCode": "S", "transactionDate": "2026-11-10"},
                {"name": "Dir", "change": 100, "transactionPrice": 0, "transactionCode": "A", "transactionDate": "2026-11-01"}]

    def earnings_calendar(self, days_ahead=30, symbol=None):
        d = (dt.date.today() + dt.timedelta(days=3)).isoformat()
        if symbol:
            far = (dt.date.today() + dt.timedelta(days=70)).isoformat()
            return [{"symbol": "FAR", "date": far, "hour": "bmo"}] if symbol == "FAR" else []
        return [{"symbol": "S010", "date": d, "hour": "amc"}]


def fake_claude_text(shortlist):
    picks = []
    for i, r in enumerate(shortlist[:11]):
        plan = r["plan"]
        picks.append({"symbol": r["symbol"], "rank": i + 1, "conviction": 5 - i // 3,
                      "thesis": f"{r['symbol']} has a strong 6-month trend and is consolidating near highs.",
                      "catalysts": ["Raised guidance"], "risks": ["Extended after a big run"],
                      "entry_low": plan["entry_low"], "entry_high": plan["entry_high"],
                      "stop": plan["stop"], "target": plan["target"], "horizon": "2-6 weeks"})
    picks.append({"symbol": "FAKE", "rank": 99})   # hallucinated ticker should be dropped
    return "Here you go:\n" + json.dumps({"market_note": "Broad market trending up.", "picks": picks})


class FakeSEC:
    def recent_filings(self, s, days=45, forms=None):
        return [{"form": "8-K", "date": "2026-11-20", "desc": "8-K", "items": "2.02,9.01"}]


def fake_top_pick_runner(decision="buy"):
    def runner(system, user, max_tokens=8000, model=None, tools=None, return_meta=False):
        assert tools and tools[0]["name"] == "web_search"
        payload = json.loads(user.split("\n", 1)[1])
        c = payload["candidates"][1]
        plan = c["first_pass"]["plan"]
        body = {"decision": decision, "symbol": c["symbol"] if decision == "buy" else None,
                "headline": "Best mix of trend and fundamentals", "why_now": "Earnings beat, insiders buying.",
                "bull_case": ["Beat estimates"], "bear_case": ["Extended"], "invalidation": "Close below 50-day",
                "entry_low": plan["entry_low"], "entry_high": plan["entry_high"], "stop": plan["stop"],
                "target": plan["target"], "horizon": "3-8 weeks", "conviction": 4,
                "runner_up": {"symbol": payload["candidates"][0]["symbol"], "reason": "Close second"},
                "web_findings": "Confirmed the contract win.", "no_buy_reason": "Market too weak" if decision != "buy" else ""}
        text = "I checked the finalists. {not json} Final answer:\n" + json.dumps(body)
        return text, {"input_tokens": 100, "server_tool_use": {"web_search_requests": 3}}, \
            {"citations": [{"url": "https://example.com/a", "title": "Contract news"}], "queries": ["S100 contract"]}
    return runner


class FakeBroker(FakeAlpaca):
    """Simulates Alpaca's trading API closely enough to test order logic."""
    from app.clients import BrokerError as _BE

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.orders, self.pos, self.cash = {}, {}, 10000.0
        self.created_at = dt.datetime.now(UTC)
        self.fill_log = []
        self.clock_t = dt.datetime.now(UTC) - dt.timedelta(days=5)

    def _fill_rec(self, sym, side, qty, price, oid):
        self.clock_t = max(self.clock_t + dt.timedelta(microseconds=1), dt.datetime.now(UTC))
        self.fill_log.append({"id": f"f{len(self.fill_log) + 1}", "activity_type": "FILL", "type": "fill",
                              "transaction_time": self.clock_t.isoformat().replace("+00:00", "Z"),
                              "symbol": sym, "side": side, "qty": str(qty), "price": str(price), "order_id": oid})

    def fills(self, after):
        a = dt.datetime.fromisoformat(after.replace("Z", "+00:00"))
        return [f for f in self.fill_log if dt.datetime.fromisoformat(f["transaction_time"].replace("Z", "+00:00")) > a]

    def portfolio_history(self, start):
        return {"base_value": 10000.0, "equity": [10000.0, 10050.0]}

    def trigger(self, oid, price):
        """Simulate a stop or target leg executing."""
        o = self.orders[oid]
        sym = o["symbol"]
        o["status"], o["filled_qty"] = "filled", o["qty"]
        for x in self.orders.values():
            if x is not o and x.get("group") == o.get("group") and x["status"] in ("new", "held"):
                x["status"] = "canceled"
        p = self.pos.pop(sym)
        self.cash += p["qty"] * price
        self._fill_rec(sym, "sell", p["qty"], price, oid)

    def _new(self, **o):
        o.setdefault("id", f"o{len(self.orders) + 1}")
        o.setdefault("filled_qty", "0")
        o.setdefault("created_at", self.created_at.isoformat().replace("+00:00", "Z"))
        o.setdefault("limit_price", None); o.setdefault("stop_price", None)
        self.orders[o["id"]] = o
        return o

    def account(self):
        eq = self.cash + sum(p["qty"] * p["price"] for p in self.pos.values())
        return {"equity": str(eq), "last_equity": str(eq - 50), "buying_power": str(self.cash * 2), "cash": str(self.cash),
                "status": "ACTIVE"}

    def asset(self, s):
        if s not in self.data:
            raise self._BE("asset not found", 404)
        return {"symbol": s, "tradable": True}

    def live_quote(self, s):
        last = self.data[s][-1]["c"]
        return {"bid": last * 0.999, "ask": last * (1.15 if s == "S003" else 1.001), "last": last}

    def positions(self):
        return [{"symbol": s, "qty": str(p["qty"]), "avg_entry_price": str(p["avg"]), "current_price": str(p["price"]),
                 "market_value": str(p["qty"] * p["price"]), "unrealized_pl": str((p["price"] - p["avg"]) * p["qty"]),
                 "unrealized_plpc": str(p["price"] / p["avg"] - 1), "change_today": "0.01"} for s, p in self.pos.items()]

    def open_orders(self):
        from app.clients import merge_open_orders
        live = ("new", "accepted", "held", "partially_filled")
        flat = [o for o in self.orders.values() if o["status"] in live and o["status"] != "held"]
        parents = []
        for o in self.orders.values():
            if o.get("is_leg"):
                continue
            legs = [x for x in self.orders.values() if x.get("is_leg") and x.get("group") == o.get("group")]
            parents.append(dict(o, legs=legs or None))
        return merge_open_orders(flat, parents)

    def get_order(self, oid):
        return self.orders[oid]

    def submit_order(self, b):
        self.submitted = getattr(self, "submitted", []) + [b]
        sym, qty = b["symbol"], b["qty"]
        if b["side"] == "sell":
            held = sum(int(o["qty"]) for o in self.open_orders() if o["symbol"] == sym and o["side"] == "sell"
                       and o["type"] == "limit" or (o["symbol"] == sym and o["side"] == "sell" and o["type"] != "limit"
                       and o.get("group") is None))
            if sym not in self.pos or held + int(qty) > self.pos[sym]["qty"]:
                raise self._BE("insufficient qty available for order", 403)
        if b.get("order_class") == "oco":
            g = f"g{len(self.orders)}"
            self._new(symbol=sym, side="sell", type="limit", qty=qty, status="new", limit_price=b["take_profit"]["limit_price"], group=g)
            sl = b["stop_loss"]
            return self._new(symbol=sym, side="sell", type="stop_limit" if "limit_price" in sl else "stop", qty=qty, status="new",
                             stop_price=sl["stop_price"], limit_price=sl.get("limit_price"), group=g, order_class="oco_leg", is_leg=True)
        if b["side"] == "sell":
            return self._new(symbol=sym, side="sell", type=b["type"], qty=qty, status="new",
                             limit_price=b.get("limit_price"), stop_price=b.get("stop_price"))
        g = f"g{len(self.orders)}"
        parent = self._new(symbol=sym, side="buy", type="limit", qty=qty, status="new", limit_price=b["limit_price"],
                           client_order_id=b["client_order_id"], order_class=b["order_class"], group=g,
                           time_in_force=b["time_in_force"])
        if "take_profit" in b:
            self._new(symbol=sym, side="sell", type="limit", qty=qty, status="held", limit_price=b["take_profit"]["limit_price"], group=g, is_leg=True)
        if "stop_loss" in b:
            sl = b["stop_loss"]
            self._new(symbol=sym, side="sell", type="stop_limit" if "limit_price" in sl else "stop", qty=qty, status="held",
                      stop_price=sl["stop_price"], limit_price=sl.get("limit_price"), group=g, is_leg=True)
        return parent

    def fill(self, oid):
        o = self.orders[oid]
        o["status"], o["filled_qty"] = "filled", o["qty"]
        price = float(o["limit_price"])
        self.pos[o["symbol"]] = {"qty": int(o["qty"]), "avg": price, "price": price}
        self._fill_rec(o["symbol"], "buy", int(o["qty"]), price, oid)
        self.cash -= int(o["qty"]) * price
        for x in self.orders.values():
            if x.get("group") == o.get("group") and x["status"] == "held" and x["type"] == "limit":
                x["status"] = "new"   # like Alpaca: target goes live, stop stays "held"

    def replace_order(self, oid, body):
        o = self.orders[oid]
        if o.get("order_class") == "oto":
            raise self._BE("replacement not supported for oto", 422)
        o["status"] = "replaced"
        n = dict(o, id=None, status="held" if o["status"] == "held" else "new", **body)
        n.pop("id")
        return self._new(**n)

    def cancel_order(self, oid):
        o = self.orders[oid]
        for x in self.orders.values():
            if (x is o or (o.get("group") and x.get("group") == o.get("group"))) and x["status"] in ("new", "held", "accepted"):
                x["status"] = "canceled"

    def close_position(self, s):
        if any(o["symbol"] == s and o["side"] == "sell" for o in self.open_orders()):
            raise self._BE("insufficient qty available", 403)
        p = self.pos.pop(s)
        self.cash += p["qty"] * p["price"]
        o = self._new(symbol=s, side="sell", type="market", qty=str(p["qty"]), status="filled")
        self._fill_rec(s, "sell", p["qty"], p["price"], o["id"])
        return o
