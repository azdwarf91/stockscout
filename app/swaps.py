"""Swap review: for each holding, would one of today's candidates be a clearly better use of
that money? Recommendations only; nothing is traded here."""
import datetime as dt
import json
import logging
import re

from . import clients, compare, config, exits, toppick, trading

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
the account mode is paper.
- Holdings come with deeper research (earnings surprises, insider buys/sells, recent SEC filings, \
sector-ETF strength, analyst ratings, recent headlines). Use it.

Be specific, like a trader explaining a decision to a colleague:
- In every reason, name the BEST alternative you considered for that holding and the specific \
numbers that made it lose (or win): e.g. "PLMR has 2.0:1 from today vs 1.2:1 for PGNY, but ...".
- Mention the holding's latest earnings or guidance if the research has it; never guess.
- Label anything that is an inference rather than a fact in the data with "(unverified)".
- The summary must say something specific about each holding, not a generic "all intact".

Use only the data given. Return ONLY JSON:
{"summary": "one or two sentences overall, specific to each holding",
 "holdings": [{"symbol": "HELD", "verdict": "keep" or "swap", "swap_to": "TICKER or null",
   "confidence": 1-5, "reason": "2-3 sentences with specific numbers from the table",
   "best_alternative": "TICKER: one line on why it lost (or won), with numbers",
   "holding_outlook": "one line", "candidate_edge": "one line, only for swaps"}]}"""

SLIM = ("symbol", "name", "sector", "source", "reviewed", "price", "score", "upside", "downside", "rr_now",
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


def review(engine, runner=None):
    runner = runner or clients.claude
    pf = trading.portfolio(engine.alpaca)
    recs = exits.track(pf["positions"])
    for p in pf["positions"]:
        r = recs.get(p["symbol"], {})
        p["gain_R"] = (p["price"] - p["avg"]) / r["R"] if r.get("R") else None
    sets = compare.build(engine, pf["positions"])
    research = holding_research(engine, pf["positions"]) if sets else {}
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
                                               for a in c["candidates"]]}
        items.append(item)
        inputs[sym] = item
    if not any(i["alternatives"] for i in items):
        return {"at": _now(), "summary": "No alternatives available yet (waiting for the first ranking).", "holdings": []}
    payload = {"account": {"buying_power": pf["account"]["buying_power"], "equity": pf["account"]["equity"],
                           "mode": pf["mode"]}, "market_regime": (engine.get_state().get("regime") or {}).get("level"),
               "holdings": items}
    text, usage = runner(SYSTEM, "Data:\n" + json.dumps(payload, default=str), max_tokens=3000,
                         model=config.SWAP_REVIEW_MODEL)
    m = re.search(r"\{.*\}", text, re.S)
    data = json.loads(m.group(0)) if m else {}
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
                    "ai_input": inputs.get(sym)})
    res = {"at": _now(), "summary": data.get("summary", ""), "holdings": out, "usage": usage,
           "model": config.SWAP_REVIEW_MODEL}
    trading.log_event("swap_review", None, {"swaps": [(h["symbol"], h["swap_to"]) for h in out if h["verdict"] == "swap"]},
                      result=res["summary"][:200])
    return res


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
