"""Swap review: for each holding, would one of today's candidates be a clearly better use of
that money? Recommendations only; nothing is traded here."""
import datetime as dt
import json
import logging
import re

from . import clients, compare, config, exits, sizing, toppick, trading

log = logging.getLogger("swaps")

SYSTEM = """You advise one individual investor (holding periods of days to months) on whether to \
keep each current holding or SWAP it for one of the alternatives listed with it. Every stock (held \
and alternatives) comes with the same numbers: screen score (0-100, momentum/trend quality vs the \
whole market), upside to its target, downside to its stop, reward:risk from TODAY's price, 1- and \
3-month returns, trend vs 50/200-day averages, RSI, volatility (ATR %), next earnings. Holdings also \
have gain in R (R = buy price minus original stop), days held, the thesis at purchase and recent \
headlines. Alternatives marked reviewed=true were already vetted by an analyst (thesis included); \
reviewed=false ones are screen-only same-industry peers (no news check).

For EACH holding decide "keep" or "swap" (to one of ITS listed alternatives). Swap only when the \
alternative is clearly better looking forward: notably better reward:risk from today, stronger trend \
or score, intact thesis versus a stalling or broken one. Account for switching costs (spreads; in a \
live taxable account short-term gains tax) and the fact that a holding with a raised/breakeven stop \
has little risk left. Prefer reviewed alternatives; if you pick an unreviewed one, say so. Never \
suggest the same alternative for two holdings. When in doubt, keep.

Judging holdings, especially ones that are down:
- Decide on what is likely FROM HERE, not on the price paid. Never hold a loser just to get back \
to even (sunk cost).
- Thesis broken (negative news, earnings miss, trend lost: below a falling 50-day average, \
clustered insider selling, dilution filings like S-1/S-3/424B5) -> prefer selling or swapping, \
even at a loss.
- Down but thesis intact and a normal pullback above the stop -> holding can be right; the stop \
already caps the loss.
- Near the stop, reward:risk from today looks artificially good because little downside is left \
before the stop; do not let that alone justify holding.
- Taxes: in a LIVE account a realized loss can offset taxable gains (short-term gains are taxed \
higher), so exiting a loser costs less than exiting a winner held under a year. Ignore taxes when \
the account mode is paper. Otherwise treat a paper account EXACTLY like real money: it is a test \
of the real decisions, so "paper account" is never a reason to swap or not to swap. The market \
regime alone is not a reason either; judge each holding against its alternatives.
- Holdings come with deeper research (earnings surprises, insider buys/sells, recent SEC filings, \
sector-ETF strength, analyst ratings, recent headlines). Use it.
- Your swap verdicts are carried out automatically (the holding is sold and the replacement bought), so \
say "swap" only when you would act on it with real money.
- Write for the investor: never use internal field names (such as rr_now); say "reward:risk from \
today" and similar plain words.
- Routine insider selling (steady executive sales in a fast-growing stock after a big run) is weak \
evidence and is common to most momentum stocks, so it rarely separates a holding from an alternative. \
Unusual selling (several top executives at once, a sudden change of pattern) or insider buying matter.

Be specific, like a trader explaining a decision to a colleague:
- In every reason, name the BEST alternative you considered for that holding and the specific \
numbers that made it lose (or win): e.g. "PLMR has 2.0:1 from today vs 1.2:1 for PGNY, but ...".
- Mention the holding's latest earnings or guidance if the research has it; never guess.
- Label anything that is an inference rather than a fact in the data with "(unverified)".
- The summary must say something specific about each holding, not a generic "all intact".
- Every alternative listed passes the same buy rules as the Buy plan at its buy_limit (reward:risk \
of at least the minimum, stop not too tight); rr_at_buy is its reward:risk at that price. A swap buys \
at buy_limit (a limit order slightly below today's price when today's price fails the rule). Stocks \
that fail are listed in "left_out_fails_buy_rules" and cannot be swap targets.
- A holding near its target is the plan WORKING, not a weakness: its reward:risk from today is low \
because most of the move has happened. Do not swap a holding for that reason alone. Swap only if \
its thesis is weakening (trend breaking, its watch level threatened, negative news or filings, \
dead money) AND the alternative is clearly better. A holding bought in the last 5 trading days \
needs a broken or weakening thesis to be swapped; switching costs and chasing outweigh small edges.
- Every alternative listed is affordable for this account after selling the holding; ones that are
  not (a share costs more than the account can pay, or one share risks too much) are listed in
  "left_out_too_expensive" and cannot be swap targets.

Use only the data given. Inside text values never use double quotes (use single quotes). Return ONLY JSON:
{"summary": "one or two sentences overall, specific to each holding",
 "holdings": [{"symbol": "HELD", "verdict": "keep" or "swap", "swap_to": "TICKER or null",
   "confidence": 1-5, "reason": "2-3 sentences with specific numbers from the table",
   "best_alternative": "TICKER: one line on why it lost (or won), with numbers",
   "holding_outlook": "one line", "candidate_edge": "one line, only for swaps"}]}"""

SLIM = ("symbol", "name", "sector", "source", "reviewed", "price", "buy_limit", "rr_at_buy", "score", "upside",
        "downside", "rr_now",
        "r1m", "r3m", "above_50d", "above_200d", "rsi", "atr_pct", "off_high", "earnings", "stop", "target",
        "conviction", "thesis", "analysts", "flags")


def _r(v):
    return round(v, 4) if isinstance(v, float) else v


def holding_research(engine, positions):
    """Same deeper research the Top Pick gets, for the stocks you hold."""
    items = [{"symbol": p["symbol"],
              "sector": (engine.profiles.get(p["symbol"]) or {}).get("sector")} for p in positions]
    try:
        deep = toppick.gather(items, engine.history, engine.alpaca, engine.finnhub, engine.sec,
                              engine.etf_feat, engine.spy_feat)
    except Exception as e:
        log.info("holding research: %s", e)
        deep = {}
    out = {}
    for it in items:
        d = dict(deep.get(it["symbol"]) or {})
        d.pop("last_30_volumes_k", None)
        if d.get("last_30_closes"):
            d["last_10_closes"] = d.pop("last_30_closes")[-10:]
        d["articles"] = [{k: a.get(k) for k in ("date", "source", "headline")} for a in (d.get("articles") or [])[:4]]
        try:
            rec = engine.finnhub.recommendation(it["symbol"])
            if rec:
                d["analysts"] = {k: rec.get(k) for k in ("period", "strongBuy", "buy", "hold", "sell", "strongSell")}
        except Exception:
            pass
        out[it["symbol"]] = d
    return out


def _swap_budget(pos, snap):
    """Money and risk available if this holding were sold: its sale value plus free cash, and the
    per-trade risk budget limited by the total-risk room that selling it would free."""
    eq = snap["equity"] or 0
    free = snap["cash"] - snap["pending_cost"] - eq * config.CASH_RESERVE_PCT / 100
    stop = (pos.get("stop") or {}).get("price")
    hold_risk = max(0.0, pos["avg"] - stop) * pos["qty"] if stop else 0.10 * pos["avg"] * pos["qty"]
    cash = pos["qty"] * pos["price"] + max(free, 0)
    room = eq * config.MAX_TOTAL_RISK_PCT / 100 - (snap["open_risk"] - hold_risk)
    risk = min(eq * config.RISK_PER_TRADE_PCT / 100, room)
    return cash, risk


def _apply_buy_rules(cand):
    """Hold a swap target to the same rules as the Buy plan: stop at least MIN_STOP_ATR daily ranges
    below the buy price and reward:risk of at least MIN_REWARD_RISK at that price. Buys at today's
    price if it passes; otherwise at a limit price within 3% below where it does; otherwise not
    eligible. Sets buy_limit/stop/rr_at_buy on the candidate and returns True if eligible."""
    price, stop, target = cand.get("price"), cand.get("stop"), cand.get("target")
    if not (price and stop and target and target > price > stop):
        return False
    atr = (cand.get("atr_pct") or 0) * price or None
    dec, plan, wl, _notes = toppick.apply_guardrails(
        "buy_now", {"entry_low": price, "entry_high": price, "stop": stop, "target": target}, price, atr)
    if dec == "buy_now":
        buy = price
    elif wl and wl >= 0.97 * price:
        buy = wl
    else:
        return False
    cand["stop"] = plan["stop"]
    cand["buy_limit"] = round(buy, 2)
    cand["rr_at_buy"] = round((target - buy) / (buy - plan["stop"]), 2)
    return True


def _affordable(cand, cash, risk):
    """Could the account buy at least one share of this candidate after the sale, within risk limits?"""
    price = cand.get("buy_limit") or cand.get("price")
    if not price or price > cash:
        return False
    stop = cand.get("stop")
    return not stop or price - stop <= risk


def _just_sold(minutes=60):
    """Symbols sold in the last hour (AI exit, swap sell or Sell now), from the trade log."""
    now = dt.datetime.now(dt.timezone.utc)
    out = set()
    for e in trading.read_log(200):
        if e.get("error") or e.get("action") not in ("ai_exit", "sell_now", "swap_sell"):
            continue
        if e["action"] == "ai_exit" and "price" not in (e.get("details") or {}):
            continue                      # an exit-level change, not a sale
        try:
            if now - dt.datetime.fromisoformat(e["at"]) <= dt.timedelta(minutes=minutes):
                out.add(e["symbol"])
        except (KeyError, ValueError):
            pass
    return out


def review(engine, runner=None):
    runner = runner or clients.claude
    pf = trading.portfolio(engine.alpaca)
    # a position the exit manager (or you) just sold can still be listed for a moment while the sale
    # fills; comparing it would recommend swapping a stock you no longer own
    closing = _just_sold()
    pf["positions"] = [p for p in pf["positions"] if p["symbol"] not in closing]
    recs = exits.track(pf["positions"])
    for p in pf["positions"]:
        r = recs.get(p["symbol"], {})
        p["gain_R"] = (p["price"] - p["avg"]) / r["R"] if r.get("R") else None
    sets = compare.build(engine, pf["positions"])
    # only alternatives the account could actually buy after selling the holding
    snap = sizing.account_snapshot(pf)
    pos_by = {p["symbol"]: p for p in pf["positions"]}
    too_big, fails = {}, {}
    for c in sets:
        pos = pos_by.get(c["symbol"])
        if not pos:
            continue
        cash, risk = _swap_budget(pos, snap)
        ok_rules = [a for a in c["candidates"] if _apply_buy_rules(a)]
        keep = [a for a in ok_rules if _affordable(a, cash, risk)]
        too_big[c["symbol"]] = [a["symbol"] for a in ok_rules if a not in keep]
        fails[c["symbol"]] = [a["symbol"] for a in c["candidates"] if a not in ok_rules]
        # only alternatives that clearly beat the holding are worth an AI call
        h = c.get("holding") or {}
        if h.get("rr_now") is not None or h.get("score") is not None:
            keep = [a for a in keep if (a.get("rr_at_buy") or 0) >= (h.get("rr_now") or 0) + 0.5
                    or (a.get("score") or 0) >= (h.get("score") or 0) + 3]
        c["candidates"] = keep
    # fresh positions aren't compared: a swap within days of buying is churn (and costs an AI call)
    young = set()
    for c in sets:
        first = (recs.get(c["symbol"]) or {}).get("first_seen")
        try:
            if (dt.date.today() - dt.date.fromisoformat(first)).days < config.SWAP_MIN_DAYS_HELD:
                young.add(c["symbol"])
        except (TypeError, ValueError):
            pass
    for c in sets:
        if c["symbol"] in young:
            c["candidates"] = []
    research = holding_research(engine, pf["positions"]) if any(c["candidates"] for c in sets) else {}
    if not sets:
        return {"at": _now(), "summary": "No holdings to review.", "holdings": []}
    items, inputs = [], {}
    for c in sets:
        sym = c["symbol"]
        rec = recs.get(sym, {})
        try:
            news = [n.get("headline") for n in (engine.finnhub.company_news(sym) or [])[:5]]
        except Exception:
            news = []
        h = {k: _r(c["holding"].get(k)) for k in SLIM + ("shares", "avg", "pl_pct", "gain_R")}
        h.update(days_held=(dt.date.today() - dt.date.fromisoformat(rec.get("first_seen", dt.date.today().isoformat()))).days,
                 thesis_at_buy=(rec.get("plan_at_buy") or {}).get("thesis"), flags=rec.get("flags"), news_7d=news,
                 research=research.get(sym))
        item = {"holding": h, "alternatives": [{k: _r(a.get(k)) for k in SLIM if a.get(k) is not None}
                                               for a in c["candidates"]],
                "left_out_too_expensive": too_big.get(sym, []),
                "left_out_fails_buy_rules": fails.get(sym, [])}
        items.append(item)
        inputs[sym] = item
    if not any(i["alternatives"] for i in items):
        return {"at": _now(), "holdings": [], "no_ai": True,
                "summary": "No alternative clearly beats a holding that's at least "
                           f"{config.SWAP_MIN_DAYS_HELD} days old, so Claude wasn't asked (no AI cost). "
                           "Holdings are kept."}
    payload = {"account": {"buying_power": pf["account"]["buying_power"], "equity": pf["account"]["equity"],
                           "mode": pf["mode"]}, "market_regime": (engine.get_state().get("regime") or {}).get("level"),
               "holdings": items}
    text, usage = runner(SYSTEM, "Data:\n" + json.dumps(payload, default=str), max_tokens=5000,
                         model=config.SWAP_REVIEW_MODEL)
    data = clients.parse_json(text, runner=runner, model=config.LIGHT_REVIEW_MODEL, require="holdings")
    allowed = {c["symbol"]: {a["symbol"]: a for a in c["candidates"]} for c in sets}
    used, out = set(), []
    for h in data.get("holdings", []):
        sym = str(h.get("symbol", "")).upper()
        if sym not in allowed:
            continue
        to = str(h.get("swap_to") or "").upper() or None
        ok = h.get("verdict") == "swap" and to in allowed[sym] and to not in used
        if ok:
            used.add(to)
        try:
            conf = max(1, min(5, int(h.get("confidence") or 3)))
        except (TypeError, ValueError):
            conf = 3
        cand = allowed[sym].get(to) if ok else None
        out.append({"symbol": sym, "verdict": "swap" if ok else "keep", "swap_to": to if ok else None,
                    "confidence": conf, "reason": h.get("reason", ""),
                    "best_alternative": h.get("best_alternative", ""),
                    "holding_outlook": h.get("holding_outlook", ""),
                    "candidate_edge": h.get("candidate_edge", "") if ok else "",
                    "candidate_reviewed": bool(cand and cand.get("reviewed")),
                    "swap_plan": ({"limit": cand.get("buy_limit"), "stop": cand.get("stop"),
                                   "target": cand.get("target"), "rr": cand.get("rr_at_buy"),
                                   "is_pullback": bool(cand.get("buy_limit") and cand.get("price")
                                                       and cand["buy_limit"] < cand["price"])} if cand else None),
                    "ai_input": inputs.get(sym)})
    res = {"at": _now(), "summary": data.get("summary", ""), "holdings": out, "usage": usage,
           "model": config.SWAP_REVIEW_MODEL}
    trading.log_event("swap_review", None, {"swaps": [(h["symbol"], h["swap_to"]) for h in out if h["verdict"] == "swap"]},
                      result=res["summary"][:200])
    return res


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
