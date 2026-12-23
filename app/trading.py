"""Order placement on Alpaca. Nothing here runs on its own except the end-of-day cleanup of
unfilled 'today only' buy orders; every order is the result of a click on the website."""
import datetime as dt
import json
import logging
import os
import time
import uuid

from . import config
from .clients import BrokerError

log = logging.getLogger("trading")


def _num(x):
    if x is None or x == "":
        return None
    v = float(x)
    return v if v > 0 else None


def px(p):
    """Alpaca price increments: 2 decimals at/above $1, 4 below."""
    return round(p, 2) if p >= 1 else round(p, 4)


def fmt(p):
    return f"{px(p):.2f}" if p >= 1 else f"{px(p):.4f}"


# ------------------------------------------------------------------ log
def log_event(action, symbol, details, result=None, error=None):
    rec = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "action": action,
           "symbol": symbol, "details": details, "result": result, "error": error}
    try:
        with open(os.path.join(config.DATA_DIR, "trades.jsonl"), "a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
    except OSError as e:
        log.warning("trade log: %s", e)
    log.info("TRADE %s %s %s %s", action, symbol, error or "ok", details)


def read_log(n=20):
    try:
        with open(os.path.join(config.DATA_DIR, "trades.jsonl")) as fh:
            lines = fh.readlines()[-n:]
        return [json.loads(x) for x in reversed(lines)]
    except OSError:
        return []


# ------------------------------------------------------------------ new orders
def normalize(p):
    try:
        qty = int(float(p.get("qty") or 0))
    except (TypeError, ValueError):
        qty = 0
    n = {"symbol": str(p.get("symbol") or "").strip().upper(), "qty": qty,
         "limit": _num(p.get("limit")), "stop": _num(p.get("stop")),
         "stop_limit": _num(p.get("stop_limit")) if p.get("use_stop_limit") else None,
         "target": _num(p.get("target")),
         "entry": p.get("entry") if p.get("entry") in ("gtc", "wait") else "day",
         "expires": str(p.get("expires") or "")[:10]}
    if n["entry"] == "wait":
        try:
            dt.date.fromisoformat(n["expires"])
        except ValueError:
            n["entry"] = "gtc"          # no valid expiry date: treat as good-until-canceled
    for k in ("limit", "stop", "stop_limit", "target"):
        if n[k] is not None:
            n[k] = px(n[k])
    return n


def _cid(n):
    """Tag our orders: ss-d- (today only), ss-g- (until canceled), ss-wYYYYMMDD- (pullback, expires)."""
    if n["entry"] == "wait":
        return f"ss-w{n['expires'].replace('-', '')}-{uuid.uuid4().hex[:16]}"
    return f"ss-{'d' if n['entry'] == 'day' else 'g'}-{uuid.uuid4().hex[:20]}"


def wait_expiry(cid):
    """Expiry date of a pullback order from its tag, or None."""
    if cid and cid.startswith("ss-w") and len(cid) > 12:
        try:
            return dt.date(int(cid[4:8]), int(cid[8:10]), int(cid[10:12]))
        except ValueError:
            return None
    return None


def build_order(n):
    body = {"symbol": n["symbol"], "qty": str(n["qty"]), "side": "buy", "type": "limit",
            "limit_price": fmt(n["limit"]),
            "client_order_id": _cid(n)}
    stop_leg = None
    if n["stop"]:
        stop_leg = {"stop_price": fmt(n["stop"])}
        if n["stop_limit"]:
            stop_leg["limit_price"] = fmt(n["stop_limit"])
    if n["stop"] and n["target"]:
        body.update(order_class="bracket", time_in_force="gtc",
                    take_profit={"limit_price": fmt(n["target"])}, stop_loss=stop_leg)
    elif n["stop"]:
        body.update(order_class="oto", time_in_force="gtc", stop_loss=stop_leg)
    elif n["target"]:
        body.update(order_class="oto", time_in_force="gtc", take_profit={"limit_price": fmt(n["target"])})
    else:
        body.update(order_class="simple", time_in_force=n["entry"])
    return body


def preview(broker, params, context=None):
    context = context or {}
    n = normalize(params)
    errors, warnings, info = [], [], []
    if not n["symbol"]:
        return {"ok": False, "errors": ["Enter a symbol."], "warnings": [], "info": []}
    try:
        asset = broker.asset(n["symbol"])
        if not asset.get("tradable"):
            errors.append(f"{n['symbol']} is not tradable on Alpaca.")
    except BrokerError:
        return {"ok": False, "errors": [f"Unknown symbol {n['symbol']}."], "warnings": [], "info": []}
    q = {}
    try:
        q = broker.live_quote(n["symbol"])
    except BrokerError as e:
        warnings.append(str(e))
    acct = broker.account()
    clock = broker.clock()
    bp = float(acct.get("buying_power") or 0)
    equity = float(acct.get("equity") or 0)

    if n["qty"] < 1:
        errors.append("Quantity must be at least 1 whole share.")
    if not n["limit"]:
        errors.append("Enter a buy limit price.")
    if n["limit"] and n["stop"] and n["stop"] >= n["limit"]:
        errors.append("The stop must be below the buy price.")
    if n["limit"] and n["target"] and n["target"] <= n["limit"]:
        errors.append("The target must be above the buy price.")
    if n["stop_limit"] and n["stop"] and n["stop_limit"] > n["stop"]:
        errors.append("For a stop-limit, the limit must be at or below the stop price.")

    numbers = {}
    if n["limit"] and n["qty"] > 0:
        cost = n["qty"] * n["limit"]
        numbers = {"cost": round(cost, 2), "pct_buying_power": round(100 * cost / bp, 1) if bp else None,
                   "pct_equity": round(100 * cost / equity, 1) if equity else None,
                   "buying_power": bp, "equity": equity}
        if n["stop"]:
            numbers["risk"] = round(n["qty"] * (n["limit"] - (n["stop_limit"] or n["stop"])), 2)
            numbers["risk_pct_equity"] = round(100 * numbers["risk"] / equity, 2) if equity else None
        if n["target"]:
            numbers["reward"] = round(n["qty"] * (n["target"] - n["limit"]), 2)
        if n["stop"] and n["target"]:
            numbers["reward_risk"] = round((n["target"] - n["limit"]) / (n["limit"] - n["stop"]), 2)
        core_val = core_value(broker) if config.CORE_ENABLED and n["symbol"] != config.CORE_ETF else 0.0
        if cost > bp and bp + core_val >= cost and clock.get("is_open"):
            info.append(f"Stock Scout will first sell about ${cost - bp + 1:,.2f} of {config.CORE_ETF} "
                        "(where idle cash is kept) to pay for this.")
        elif cost > bp:
            errors.append(f"Cost ${cost:,.2f} is more than your buying power ${bp:,.2f}"
                          + (f" (idle cash is in {config.CORE_ETF}, which can only be sold while the market "
                             "is open)" if core_val and not clock.get("is_open") else "") + ".")
        elif numbers["pct_buying_power"] and numbers["pct_buying_power"] > config.BIG_ORDER_WARN_PCT:
            warnings.append(f"This uses {numbers['pct_buying_power']:.0f}% of your buying power.")

    last, bid, ask = q.get("last"), q.get("bid"), q.get("ask")
    ref = ask if (ask and last and ask <= last * 1.01) else (last or ask)
    if n["limit"] and ref:
        if n["limit"] >= ref:
            info.append(f"Your limit ${n['limit']:.2f} is at/above the live price ${ref:.2f}, so it should fill right away"
                        + (" once the market opens." if not clock.get("is_open") else "."))
        elif n["limit"] < ref * 0.97:
            warnings.append(f"Your limit is {100 * (1 - n['limit'] / ref):.1f}% below the live price; it may not fill"
                            + (" today." if n["entry"] == "day" else "."))
    if bid and ask and bid > 0 and (ask - bid) / ((ask + bid) / 2) > 0.01:
        warnings.append(f"Wide bid/ask spread on IEX (${bid:.2f} / ${ask:.2f}); prices may be less reliable.")
    plan = context.get("plan") or {}
    if n["limit"] and plan.get("entry_high") and n["limit"] > plan["entry_high"] * 1.005:
        warnings.append(f"Buy price is above the plan's buy zone (${plan['entry_low']:.2f}–{plan['entry_high']:.2f}). "
                        "Chasing lowers the reward and raises the risk.")
    if n["stop"] and n["limit"]:
        dist = (n["limit"] - n["stop"]) / n["limit"]
        if dist > 0.15:
            warnings.append(f"Stop is {dist * 100:.0f}% below your buy price; that's a wide stop.")
        elif dist < 0.01:
            warnings.append("Stop is less than 1% below the buy price; normal price wiggles may trigger it.")
    if not n["stop"]:
        warnings.append("No stop-loss: nothing will limit your loss if it drops.")
    atr = context.get("atr")
    # a cent of slack: prices round to the cent, so "exactly 1.5x" can come out a cent short
    if n["stop"] and n["limit"] and atr and n["limit"] - n["stop"] < config.MIN_STOP_ATR * atr - 0.011:
        warnings.append(f"Stop is only ${n['limit'] - n['stop']:.2f} below your buy price, about "
                        f"{(n['limit'] - n['stop']) / atr:.1f}x this stock's normal daily range (${atr:.2f}). "
                        f"Ordinary swings often hit stops this close; Stock Scout uses at least "
                        f"{config.MIN_STOP_ATR:g}x (about ${n['limit'] - config.MIN_STOP_ATR * atr:.2f}).")
    if n["stop"] and n["target"] and n["limit"] and n["limit"] > n["stop"]:
        rr = (n["target"] - n["limit"]) / (n["limit"] - n["stop"])
        if rr < config.MIN_REWARD_RISK:
            ok = (n["target"] + config.MIN_REWARD_RISK * n["stop"]) / (1 + config.MIN_REWARD_RISK)
            warnings.append(f"Reward:risk at ${n['limit']:.2f} is {rr:.1f}:1, below Stock Scout's "
                            f"{config.MIN_REWARD_RISK:g}:1 minimum. It reaches {config.MIN_REWARD_RISK:g}:1 "
                            f"at a buy price of about ${ok:.2f}.")
    if n["stop_limit"]:
        warnings.append("Stop-limit can fail to sell if the price gaps below your limit (e.g. bad news overnight).")
    if context.get("earnings"):
        try:
            days = (dt.date.fromisoformat(context["earnings"][:10]) - dt.date.today()).days
            if 0 <= days <= 21:
                warnings.append(f"Earnings on {context['earnings']}: a stop can't protect against an overnight gap.")
        except ValueError:
            pass
    rg = context.get("regime") or {}
    if rg.get("level") == "downtrend":
        warnings.append("Market downtrend: Stock Scout has paused new buys. In a 6-year backtest, buys made in "
                        "downtrends lost money on average (-0.24R per trade). Consider staying in cash.")
    elif rg.get("level") == "caution":
        warnings.append(f"{rg['label']}: {rg['text']}")
    if not clock.get("is_open"):
        info.append("Market is closed: the order will start working at the next open.")
    if n["entry"] == "day":
        info.append("Buy is good for today only: if it hasn't filled by the close, Stock Scout cancels it.")
    elif n["entry"] == "wait":
        info.append(f"Pullback order: waits for the price to come down to your limit, through the close on "
                    f"{n['expires']}; Stock Scout cancels it after that, or sooner if the morning review "
                    f"finds the story has changed.")
    else:
        info.append("Buy stays open until filled or canceled (Alpaca cancels after 90 days).")
    if n["stop"] or n["target"]:
        info.append("Stop and target activate when the buy fills and stay until one of them fills or you cancel.")
    try:
        for p in broker.positions():
            if p["symbol"] == n["symbol"]:
                info.append(f"You already hold {p['qty']} shares of {n['symbol']}.")
    except BrokerError:
        pass

    return {"ok": not errors, "errors": errors, "warnings": warnings, "info": info, "quote": q,
            "numbers": numbers, "order": build_order(n) if not errors else None,
            "mode": config.TRADING_MODE, "market_open": bool(clock.get("is_open"))}


def core_value(broker):
    try:
        p = next((x for x in broker.positions() if x["symbol"] == config.CORE_ETF), None)
        return float(p["market_value"]) if p else 0.0
    except BrokerError:
        return 0.0


def core_trade(broker, side, dollars, why):
    """Buy or sell a dollar amount of the core fund (fractional shares, market order, today only)."""
    dollars = round(float(dollars), 2)
    if dollars < 1:
        return None
    body = {"symbol": config.CORE_ETF, "notional": f"{dollars:.2f}", "side": side, "type": "market",
            "time_in_force": "day", "client_order_id": f"ss-core-{uuid.uuid4().hex[:16]}"}
    try:
        o = broker.submit_order(body)
    except BrokerError as e:
        log_event(f"core_{side}", config.CORE_ETF, body, error=str(e))
        raise
    log_event(f"core_{side}", config.CORE_ETF, body, result=why)
    return o


def ensure_cash(broker, cost):
    """Before a buy: if buying power is short, sell just enough of the core fund to cover it."""
    if not config.CORE_ENABLED:
        return 0.0
    acct = broker.account()
    bp = float(acct.get("buying_power") or 0)
    short = cost - bp
    if short <= 0:
        return 0.0
    reserve = float(acct.get("equity") or 0) * config.CASH_RESERVE_PCT / 100
    if not broker.clock().get("is_open"):
        return 0.0
    have = core_value(broker)
    if have <= 0:
        return 0.0
    if have < short:
        return 0.0                        # not enough in the fund either; preview will say so
    amt = min(have, short + reserve + 1.0)   # also keep the cash reserve as real cash
    core_trade(broker, "sell", amt, f"cash for a buy costing ${cost:,.2f}")
    t0 = time.time()
    while time.time() - t0 < 10:
        if float(broker.account().get("buying_power") or 0) >= cost:
            break
        time.sleep(0.7)
    return amt


def place(broker, params, context=None):
    n0 = normalize(params)
    if n0["symbol"] != config.CORE_ETF and n0["limit"] and n0["qty"]:
        ensure_cash(broker, n0["qty"] * n0["limit"])
    pv = preview(broker, params, context)
    if not pv["ok"]:
        raise BrokerError("; ".join(pv["errors"]))
    body = pv["order"]
    try:
        o = broker.submit_order(body)
    except BrokerError as e:
        log_event("buy", body["symbol"], body, error=str(e))
        raise
    log_event("buy", body["symbol"], body, result={"id": o.get("id"), "status": o.get("status")})
    return {"order": _slim(o), "preview": pv}


# ------------------------------------------------------------------ portfolio
def _slim(o):
    return {k: o.get(k) for k in ("id", "client_order_id", "symbol", "side", "type", "qty", "filled_qty",
                                  "limit_price", "stop_price", "status", "order_class", "time_in_force",
                                  "created_at", "filled_avg_price", "expires_at")}


def _exit_orders(orders, symbol, include_held=False):
    out = {"stop": None, "target": None, "all": []}
    for o in orders:
        if o["symbol"] != symbol or o["side"] != "sell":
            continue
        if o["status"] == "held" and not include_held:
            continue
        out["all"].append(o)
        if o["type"] in ("stop", "stop_limit"):
            out["stop"] = {"id": o["id"], "price": _num(o.get("stop_price")), "limit": _num(o.get("limit_price"))}
        elif o["type"] == "limit":
            out["target"] = {"id": o["id"], "price": _num(o.get("limit_price"))}
    return out


# ------------------------------------------------------------------ armed pullback orders
def _armed_path():
    return os.path.join(config.DATA_DIR, "armed.json")


def load_armed():
    try:
        with open(_armed_path()) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return []


def _save_armed(items):
    tmp = _armed_path() + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(items, fh)
    os.replace(tmp, _armed_path())


def arm(params, why=""):
    """Hold a pullback order here instead of at Alpaca, so its cash can stay in the core fund."""
    items = [a for a in load_armed() if a["symbol"] != params["symbol"]]
    a = {"id": f"armed-{params['symbol']}", "symbol": params["symbol"], "qty": int(params["qty"]),
         "limit": float(params["limit"]), "stop": float(params["stop"]),
         "target": float(params["target"]) if params.get("target") else None,
         "expires": params.get("expires"), "created": dt.datetime.now(dt.timezone.utc).isoformat()}
    items.append(a)
    _save_armed(items)
    log_event("armed", a["symbol"], a, result=why)
    return a


def disarm(symbol, why=""):
    items = load_armed()
    left = [a for a in items if a["symbol"] != symbol]
    if len(left) != len(items):
        _save_armed(left)
        log_event("disarmed", symbol, {}, result=why)
        return True
    return False


def update_armed(symbol, **fields):
    items = load_armed()
    for a in items:
        if a["symbol"] == symbol:
            a.update(fields)
    _save_armed(items)


def _armed_as_pending():
    out = []
    for a in load_armed():
        out.append({"id": a["id"], "client_order_id": "armed", "symbol": a["symbol"], "side": "buy", "type": "limit",
                    "qty": str(a["qty"]), "filled_qty": "0", "limit_price": str(a["limit"]), "status": "armed",
                    "created_at": a.get("created"), "stop": {"price": a["stop"]},
                    "target": {"price": a["target"]} if a.get("target") else None, "auto_cancel": False,
                    "wait_until": a.get("expires"), "armed": True,
                    "held": bool(a.get("held") and not a.get("cleared"))})
    return out


def portfolio(broker):
    acct = broker.account()
    positions = broker.positions()
    orders = broker.open_orders()
    eq, last_eq = float(acct.get("equity") or 0), float(acct.get("last_equity") or 0)
    pending_syms = {o["symbol"] for o in orders if o["side"] == "buy"}
    pos_out, core = [], None
    for p in positions:
        if config.CORE_ENABLED and p["symbol"] == config.CORE_ETF:
            core = {"symbol": p["symbol"], "qty": float(p["qty"]), "avg": float(p["avg_entry_price"]),
                    "price": float(p.get("current_price") or 0), "value": float(p.get("market_value") or 0),
                    "pl": float(p.get("unrealized_pl") or 0), "day_pct": float(p.get("change_today") or 0)}
            continue
        # After a bracket's buy fills, Alpaca keeps the stop leg "held" (it watches the price itself)
        ex = _exit_orders(orders, p["symbol"], include_held=p["symbol"] not in pending_syms)
        pos_out.append({"symbol": p["symbol"], "qty": float(p["qty"]), "avg": float(p["avg_entry_price"]),
                        "price": float(p.get("current_price") or 0), "value": float(p.get("market_value") or 0),
                        "pl": float(p.get("unrealized_pl") or 0), "pl_pct": float(p.get("unrealized_plpc") or 0),
                        "day_pct": float(p.get("change_today") or 0),
                        "stop": ex["stop"], "target": ex["target"]})
    pending = []
    for o in orders:
        if o["side"] != "buy" or (config.CORE_ENABLED and o["symbol"] == config.CORE_ETF):
            continue
        held = [x for x in orders if x["symbol"] == o["symbol"] and x["side"] == "sell" and x["status"] == "held"]
        ex = _exit_orders(held, o["symbol"], include_held=True)
        cid = o.get("client_order_id") or ""
        we = wait_expiry(cid)
        pending.append({**_slim(o), "stop": ex["stop"], "target": ex["target"],
                        "auto_cancel": cid.startswith("ss-d-"), "wait_until": we.isoformat() if we else None})
    pos_syms = {p["symbol"] for p in positions}
    other = [_slim(o) for o in orders if o["side"] == "sell" and o["symbol"] not in pos_syms
             and not (config.CORE_ENABLED and o["symbol"] == config.CORE_ETF)
             and not (o["status"] == "held" and o["symbol"] in pending_syms)]
    return {"mode": config.TRADING_MODE, "pin_required": bool(config.TRADING_PIN),
            "account": {"equity": eq, "last_equity": last_eq, "day_pl": eq - last_eq,
                        "buying_power": float(acct.get("buying_power") or 0),
                        "cash": float(acct.get("cash") or 0), "status": acct.get("status")},
            "positions": pos_out, "pending": pending + _armed_as_pending(), "other_orders": other,
            "log": read_log(15), "core": core}


# ------------------------------------------------------------------ manage
def _wait_cleared(broker, symbol, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        left = [o for o in broker.open_orders() if o["symbol"] == symbol and o["side"] == "sell"]
        if not left:
            return True
        time.sleep(0.7)
    return False


def cancel(broker, order_id):
    if str(order_id).startswith("armed-"):
        disarm(order_id[len("armed-"):], "canceled")
        return {"ok": True}
    o = broker.get_order(order_id)
    broker.cancel_order(order_id)
    log_event("cancel", o.get("symbol"), {"id": order_id, "type": o.get("type"), "side": o.get("side")},
              result="canceled")
    return {"ok": True}


def edit_exits(broker, symbol, stop=None, stop_limit=None, target=None):
    symbol = symbol.upper()
    stop, stop_limit, target = _num(stop), _num(stop_limit), _num(target)
    stop, stop_limit, target = (px(x) if x else None for x in (stop, stop_limit, target))
    pos = next((p for p in broker.positions() if p["symbol"] == symbol), None)
    if not pos:
        raise BrokerError(f"No open position in {symbol}.")
    qty = int(float(pos["qty"]))
    if qty < 1:
        raise BrokerError("Position is less than one share; manage it in Alpaca.")
    price = float(pos.get("current_price") or 0)
    if stop and price and stop >= price:
        raise BrokerError(f"Stop ${stop:.2f} is at/above the current price ${price:.2f}; it would sell right away. Use Sell now instead.")
    if target and price and target <= price:
        raise BrokerError(f"Target ${target:.2f} is at/below the current price ${price:.2f}; it would sell right away. Use Sell now instead.")
    if stop_limit and stop and stop_limit > stop:
        raise BrokerError("For a stop-limit, the limit must be at or below the stop.")
    details = {"stop": stop, "stop_limit": stop_limit, "target": target, "qty": qty}

    orders = broker.open_orders()
    pending = any(o["symbol"] == symbol and o["side"] == "buy" for o in orders)
    ex = _exit_orders(orders, symbol, include_held=not pending)
    # 1) Prefer editing the existing orders in place (no unprotected gap)
    if stop and target and ex["stop"] and ex["target"] and bool(stop_limit) == bool(ex["stop"]["limit"]):
        try:
            if ex["stop"]["price"] != stop or (stop_limit and ex["stop"]["limit"] != stop_limit):
                body = {"stop_price": fmt(stop)}
                if stop_limit:
                    body["limit_price"] = fmt(stop_limit)
                broker.replace_order(ex["stop"]["id"], body)
            if ex["target"]["price"] != target:
                broker.replace_order(ex["target"]["id"], {"limit_price": fmt(target)})
            log_event("edit_exits", symbol, details, result="replaced in place")
            return {"ok": True, "method": "replaced"}
        except BrokerError as e:
            log.info("replace failed (%s); recreating exits", e)
    # 2) Otherwise cancel the old exits and send new ones
    for o in ex["all"]:
        try:
            broker.cancel_order(o["id"])
        except BrokerError:
            pass
    if ex["all"] and not _wait_cleared(broker, symbol):
        raise BrokerError("Old exit orders are still canceling; try again in a few seconds.")
    stop_leg = {"stop_price": fmt(stop)} if stop else None
    if stop_leg and stop_limit:
        stop_leg["limit_price"] = fmt(stop_limit)
    if stop and target:
        body = {"symbol": symbol, "qty": str(qty), "side": "sell", "type": "limit", "time_in_force": "gtc",
                "order_class": "oco", "take_profit": {"limit_price": fmt(target)}, "stop_loss": stop_leg}
    elif stop:
        body = {"symbol": symbol, "qty": str(qty), "side": "sell", "time_in_force": "gtc",
                "type": "stop_limit" if stop_limit else "stop", **stop_leg}
    elif target:
        body = {"symbol": symbol, "qty": str(qty), "side": "sell", "time_in_force": "gtc",
                "type": "limit", "limit_price": fmt(target)}
    else:
        log_event("edit_exits", symbol, details, result="all exits removed")
        return {"ok": True, "method": "removed"}
    try:
        broker.submit_order(body)
    except BrokerError as e:
        log_event("edit_exits", symbol, details, error=str(e))
        raise BrokerError(f"{e}. Your old exits were canceled. Set them again now.")
    log_event("edit_exits", symbol, details, result="recreated")
    return {"ok": True, "method": "recreated"}


def sell_now(broker, symbol):
    symbol = symbol.upper()
    for o in broker.open_orders():
        if o["symbol"] == symbol:
            try:
                broker.cancel_order(o["id"])
            except BrokerError:
                pass
    _wait_cleared(broker, symbol)
    o = broker.close_position(symbol)
    log_event("sell_now", symbol, {}, result={"id": (o or {}).get("id"), "status": (o or {}).get("status")})
    return {"ok": True, "order": _slim(o or {})}


def cancel_stale_day_entries(broker, close_cutoff):
    """Cancel unfilled 'today only' buys created before `close_cutoff` (a session close)."""
    done = []
    for o in broker.open_orders():
        cid = o.get("client_order_id") or ""
        if o["side"] != "buy" or not cid.startswith("ss-d-"):
            continue
        created = dt.datetime.fromisoformat(o["created_at"].replace("Z", "+00:00"))
        if created >= close_cutoff:
            continue
        if float(o.get("filled_qty") or 0) > 0:
            log_event("auto_cancel_skip", o["symbol"], {"id": o["id"]},
                      result="partially filled; left open so its stop/target stay attached")
            continue
        try:
            broker.cancel_order(o["id"])
            log_event("auto_cancel", o["symbol"], {"id": o["id"], "limit": o.get("limit_price")},
                      result="unfilled today-only buy canceled at the close")
            done.append(o["symbol"])
        except BrokerError as e:
            log_event("auto_cancel", o["symbol"], {"id": o["id"]}, error=str(e))
    return done


def cancel_expired_wait_orders(broker, today):
    """Cancel unfilled pullback orders whose last valid day was before `today`."""
    done = []
    for a in load_armed():
        if a.get("expires") and dt.date.fromisoformat(a["expires"][:10]) < today:
            disarm(a["symbol"], "pullback order expired unfilled")
            log_event("wait_expired", a["symbol"], {"limit": a["limit"], "until": a["expires"]},
                      result="armed pullback order expired unfilled")
            done.append(a["symbol"])
    for o in broker.open_orders():
        we = wait_expiry(o.get("client_order_id") or "")
        if o["side"] != "buy" or not we or we >= today or float(o.get("filled_qty") or 0) > 0:
            continue
        try:
            broker.cancel_order(o["id"])
            log_event("wait_expired", o["symbol"], {"id": o["id"], "limit": o.get("limit_price"), "until": we.isoformat()},
                      result="pullback order expired unfilled")
            done.append(o["symbol"])
        except BrokerError as e:
            log_event("wait_expired", o["symbol"], {"id": o["id"]}, error=str(e))
    return done


def cancel_waiting_buys(broker, why):
    """Cancel every unfilled buy order Stock Scout placed (pullback, good-till-canceled or day). Used
    when the market turns to a downtrend: the backtest showed entries in a downtrend lose money."""
    done = []
    for a in load_armed():
        disarm(a["symbol"], why)
        done.append(a["symbol"])
    for o in broker.open_orders():
        cid = o.get("client_order_id") or ""
        if o["side"] != "buy" or not cid.startswith("ss-") or cid.startswith("ss-core-") \
                or float(o.get("filled_qty") or 0) > 0:
            continue
        try:
            broker.cancel_order(o["id"])
            log_event("buy_canceled", o["symbol"], {"id": o["id"], "limit": o.get("limit_price")}, result=why)
            done.append(o["symbol"])
        except BrokerError as e:
            log_event("buy_canceled", o["symbol"], {"id": o["id"]}, error=str(e))
    return done


def waiting_orders(broker):
    """Open, unfilled pullback orders with their bracket levels."""
    orders = broker.open_orders()
    out = []
    for o in orders:
        we = wait_expiry(o.get("client_order_id") or "")
        if o["side"] != "buy" or not we:
            continue
        held = [x for x in orders if x["symbol"] == o["symbol"] and x["side"] == "sell" and x["status"] == "held"]
        ex = _exit_orders(held, o["symbol"], include_held=True)
        out.append({"id": o["id"], "symbol": o["symbol"], "qty": o.get("qty"), "limit": _num(o.get("limit_price")),
                    "stop": (ex["stop"] or {}).get("price"), "target": (ex["target"] or {}).get("price"),
                    "until": we.isoformat(), "placed": o.get("created_at"),
                    "filled_qty": o.get("filled_qty")})
    for a in load_armed():
        w = {"id": a["id"], "symbol": a["symbol"], "qty": str(a["qty"]), "limit": a["limit"], "stop": a["stop"],
             "target": a.get("target"), "until": a.get("expires"), "placed": a.get("created"), "filled_qty": "0",
             "armed": True}
        if a.get("held") and not a.get("cleared"):
            w["note"] = ("the price fell well below this limit since the last review; it was held, not sent. "
                         "Keep it only if the story is intact (it is sent right after this review if kept).")
        out.append(w)
    return out
