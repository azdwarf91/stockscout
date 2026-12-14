"""Scorecard: how the account and the system's decisions are doing, measured against simply
holding the S&P 500 (SPY) over the same period.

Built from Alpaca's own fill history (so it includes trades placed anywhere), the order types
(stop / target / market) and Stock Scout's activity log (to tell AI sells and swaps apart)."""
import datetime as dt
import json
import logging
import os
import threading
from collections import defaultdict, deque

from . import config, trading

log = logging.getLogger("scorecard")
_lock = threading.Lock()


def _p(name):
    return os.path.join(config.DATA_DIR, name)


def _load(name, default):
    try:
        with open(_p(name)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _save(name, obj):
    tmp = _p(name) + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, default=str)
    os.replace(tmp, _p(name))


def sync_fills(broker):
    """Keep a local copy of every fill (complete fills only), and each order's type."""
    with _lock:
        fills = _load("fills.json", [])
        after = fills[-1]["transaction_time"] if fills else "2015-01-01T00:00:00Z"
        seen = {f["id"] for f in fills}
        new = [f for f in broker.fills(after) if f["id"] not in seen]
        if new:
            fills.extend(new)
            _save("fills.json", fills)
        meta = _load("order_types.json", {})
        changed = False
        for f in new:
            if f["order_id"] not in meta:
                try:
                    o = broker.get_order(f["order_id"])
                    meta[f["order_id"]] = {"type": o.get("type"), "order_class": o.get("order_class"),
                                           "client_order_id": o.get("client_order_id")}
                except Exception as e:
                    meta[f["order_id"]] = {"type": None}
                    log.info("order %s: %s", f["order_id"], e)
                changed = True
        if changed:
            _save("order_types.json", meta)
        return fills, new, meta


def _ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def sell_reason(fill, meta, events):
    """Stop / Target / AI sold / Swap / You sold."""
    kind = (meta.get(fill["order_id"]) or {}).get("type")
    if kind in ("stop", "stop_limit"):
        return "Stop"
    if kind == "limit":
        return "Target"
    sym = fill["symbol"]
    # prefer the exact order: "Sell now" logs the order id it created
    own = next((e for e in events if e["action"] == "sell_now" and isinstance(e.get("result"), dict)
                and e["result"].get("id") == fill["order_id"]), None)
    t = _ts(own["at"]) if own else _ts(fill["transaction_time"])
    near = [e for e in events if e.get("symbol") == sym and abs((_ts(e["at"]) - t).total_seconds()) < 600]
    acts = {e["action"] for e in near}
    if "ai_exit" in acts and any((e.get("details") or {}).get("price") for e in near if e["action"] == "ai_exit"):
        return "AI sold"
    if "swap_sell" in acts:
        return "Swap"
    if "sell_now" in acts:
        return "You sold"
    return "Sold"


def closed_trades(fills, meta, events, archive):
    """FIFO-match buys and sells into round trips."""
    lots = defaultdict(deque)
    trades = []
    for f in _merge_partials(fills):
        if config.CORE_ENABLED and f["symbol"] == config.CORE_ETF:
            continue                       # the core fund is the account's parking spot, not a trade
        sym, qty, price = f["symbol"], float(f["qty"]), float(f["price"])
        if f["side"] == "buy":
            lots[sym].append([qty, price, f["transaction_time"]])
            continue
        remaining, cost, entry_time, matched = qty, 0.0, None, 0.0
        while remaining > 1e-9 and lots[sym]:
            lot = lots[sym][0]
            take = min(lot[0], remaining)
            cost += take * lot[1]
            matched += take
            entry_time = entry_time or lot[2]
            lot[0] -= take
            remaining -= take
            if lot[0] <= 1e-9:
                lots[sym].popleft()
        if matched <= 0:
            continue
        entry = cost / matched
        pnl = (price - entry) * matched
        rec = _find_archive(archive, sym, entry_time)
        R = rec.get("R") if rec else None
        managed = any(e.get("symbol") == sym and e["action"] in ("auto_exit", "ai_exit") and
                      _ts(entry_time) <= _ts(e["at"]) <= _ts(f["transaction_time"]) for e in events)
        trades.append({"symbol": sym, "qty": matched, "entry": round(entry, 4), "exit": price,
                       "entry_time": entry_time, "exit_time": f["transaction_time"],
                       "days": (_ts(f["transaction_time"]) - _ts(entry_time)).days,
                       "pnl": round(pnl, 2), "pnl_pct": price / entry - 1,
                       "r_mult": round((price - entry) / R, 2) if R else None,
                       "reason": sell_reason(f, meta, events), "managed": managed,
                       "source": ((rec or {}).get("plan_at_buy") or {}).get("source")})
    return trades


def _merge_partials(fills):
    """One order can fill in pieces (a 2-share stop filled as 1 + 1). Combine the pieces of each sell
    order into one fill at the average price, so a single exit counts as one trade."""
    out, by_order = [], {}
    for f in sorted(fills, key=lambda x: x["transaction_time"]):
        oid = f.get("order_id")
        if f["side"] != "sell" or not oid:
            out.append(f)
            continue
        if oid in by_order:
            m = by_order[oid]
            q0, q1 = float(m["qty"]), float(f["qty"])
            m["price"] = (q0 * float(m["price"]) + q1 * float(f["price"])) / (q0 + q1)
            m["qty"] = q0 + q1
            continue
        m = dict(f)
        by_order[oid] = m
        out.append(m)
    return out


def _find_archive(archive, sym, entry_time):
    day = entry_time[:10]
    cands = [a for a in archive if a.get("symbol") == sym and (a.get("first_seen") or "") <= day]
    if not cands:
        cands = [a for a in archive if a.get("symbol") == sym]
    return max(cands, key=lambda a: a.get("first_seen") or "") if cands else None


def _stats(trades):
    if not trades:
        return {"count": 0}
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    rs = [t["r_mult"] for t in trades if t["r_mult"] is not None]
    return {"count": len(trades), "wins": len(wins), "win_rate": len(wins) / len(trades),
            "total_pnl": round(sum(t["pnl"] for t in trades), 2),
            "avg_win_pct": sum(t["pnl_pct"] for t in wins) / len(wins) if wins else None,
            "avg_loss_pct": sum(t["pnl_pct"] for t in losses) / len(losses) if losses else None,
            "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            "best": max(trades, key=lambda t: t["pnl_pct"])["symbol"],
            "worst": min(trades, key=lambda t: t["pnl_pct"])["symbol"]}


def ai_hindsight(fills, events, price_now):
    """For AI sells and swaps: would holding have been better?"""
    out = []
    for e in events:
        if e["action"] == "ai_exit" and (e.get("details") or {}).get("price"):
            sym = e["symbol"]
            sell = next((f for f in fills if f["symbol"] == sym and f["side"] == "sell" and
                         abs((_ts(f["transaction_time"]) - _ts(e["at"])).total_seconds()) < 900), None)
            sold = float(sell["price"]) if sell else e["details"]["price"]
            qty = float(sell["qty"]) if sell else None
            now = price_now(sym)
            if now:
                out.append({"kind": "AI sell", "at": e["at"], "symbol": sym, "sold_at": sold, "now": now,
                            "change_since": now / sold - 1,
                            "effect": round(qty * (sold - now), 2) if qty else None, "reason": e.get("result")})
        if e["action"] == "swap_sell":
            sym, to = e["symbol"], (e.get("details") or {}).get("to")
            sell = next((f for f in fills if f["symbol"] == sym and f["side"] == "sell" and
                         abs((_ts(f["transaction_time"]) - _ts(e["at"])).total_seconds()) < 900), None)
            buy = next((f for f in fills if f["symbol"] == to and f["side"] == "buy" and
                        _ts(f["transaction_time"]) >= _ts(e["at"])), None)
            a_now, b_now = price_now(sym), price_now(to) if to else None
            if sell and a_now:
                rec = {"kind": "Swap", "at": e["at"], "symbol": sym, "to": to, "sold_at": float(sell["price"]),
                       "now": a_now, "change_since": a_now / float(sell["price"]) - 1}
                if buy and b_now:
                    rec["to_bought_at"] = float(buy["price"])
                    rec["to_change"] = b_now / float(buy["price"]) - 1
                    rec["edge"] = rec["to_change"] - rec["change_since"]
                out.append(rec)
    return out


def core_pnl(fills, price):
    """Gain or loss on the core fund so far: realized from its sales plus unrealized on what's held."""
    lots, realized = deque(), 0.0
    for f in sorted([f for f in fills if f["symbol"] == config.CORE_ETF], key=lambda x: x["transaction_time"]):
        q, p = float(f["qty"]), float(f["price"])
        if f["side"] == "buy":
            lots.append([q, p])
            continue
        while q > 1e-9 and lots:
            take = min(lots[0][0], q)
            realized += take * (p - lots[0][1])
            lots[0][0] -= take
            q -= take
            if lots[0][0] <= 1e-9:
                lots.popleft()
    held = sum(l[0] for l in lots)
    unreal = sum(l[0] * ((price or l[1]) - l[1]) for l in lots)
    return {"held_qty": held, "realized": round(realized, 2), "unrealized": round(unreal, 2),
            "total": round(realized + unreal, 2)}


def build(broker, spy_closes_fn, price_now, bench_fn=None):
    """spy_closes_fn(start_date) -> (baseline_close, latest_price); price_now(symbol) -> float."""
    fills, _, meta = sync_fills(broker)
    events = list(reversed(trading.read_log(2000)))
    archive = _load("closed_positions.json", [])
    trades = closed_trades(fills, meta, events, archive)
    start = config.SCORECARD_START or (fills[0]["transaction_time"][:10] if fills else None)
    acct = broker.account()
    equity = float(acct.get("equity") or 0)
    vs = None
    if start:
        try:
            ph = broker.portfolio_history(start) or {}
            base = ph.get("base_value") or next((v for v in (ph.get("equity") or []) if v), None)
            spy_base, spy_now = spy_closes_fn(start)
            if base and spy_base and spy_now:
                vs = {"start": start, "account_start": base, "account_now": equity,
                      "account_return": equity / base - 1, "spy_start": spy_base, "spy_now": spy_now,
                      "spy_return": spy_now / spy_base - 1}
                vs["difference"] = vs["account_return"] - vs["spy_return"]
                vs["spy_equivalent"] = round(base * (1 + vs["spy_return"]), 2)
                if config.CORE_ENABLED and any(f["symbol"] == config.CORE_ETF for f in fills):
                    cp = core_pnl(fills, spy_now if config.CORE_ETF == "SPY" else price_now(config.CORE_ETF))
                    vs["core"] = dict(cp, symbol=config.CORE_ETF)
                    vs["trading_pnl"] = round(equity - base - cp["total"], 2)
                if bench_fn and config.BENCHMARKS:
                    try:
                        vs["benchmarks"] = [
                            {"symbol": sym, "return": now / b0 - 1, "difference": vs["account_return"] - (now / b0 - 1)}
                            for sym, (b0, now) in bench_fn(start, config.BENCHMARKS).items() if b0 and now]
                    except Exception as e:
                        log.info("benchmarks: %s", e)
                try:
                    from . import costs
                    c = costs.summary(start)
                    vs["ai_cost"] = c
                    vs["net_return"] = (equity - c["total"]) / base - 1
                    vs["net_difference"] = vs["net_return"] - vs["spy_return"]
                except Exception as e:
                    log.info("ai cost: %s", e)
        except Exception as e:
            log.info("vs SPY: %s", e)
    try:
        open_pl = sum(float(p.get("unrealized_pl") or 0) for p in broker.positions())
    except Exception:
        open_pl = None
    return {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "mode": config.TRADING_MODE,
            "vs_spy": vs, "stats": _stats(trades), "open_pl": open_pl, "trades": list(reversed(trades))[:50],
            "ai_decisions": ai_hindsight(fills, events, price_now)[-20:]}
