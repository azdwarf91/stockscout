"""Deep review: gather extra data on the current top 10 and have Claude (Opus, with web
search) choose ONE stock to buy now, or none."""
import datetime as dt
import html
import json
import logging
import re

from . import clients, config

log = logging.getLogger("toppick")

# Finnhub industry -> sector/industry ETF, used to judge whether the group is leading
INDUSTRY_ETF = {
    "Technology": "XLK", "Communications": "XLK", "Electrical Equipment": "XLI",
    "Semiconductors": "SMH", "Telecommunication": "XLC", "Media": "XLC",
    "Banking": "KRE", "Financial Services": "XLF", "Insurance": "XLF",
    "Health Care": "XLV", "Pharmaceuticals": "XLV", "Life Sciences Tools & Services": "XLV",
    "Biotechnology": "XBI",
    "Retail": "XLY", "Automobiles": "XLY", "Auto Components": "XLY",
    "Hotels, Restaurants & Leisure": "XLY", "Diversified Consumer Services": "XLY",
    "Textiles, Apparel & Luxury Goods": "XLY", "Leisure Products": "XLY", "Distributors": "XLY",
    "Consumer products": "XLP", "Beverages": "XLP", "Food Products": "XLP", "Tobacco": "XLP",
    "Energy": "XLE",
    "Aerospace & Defense": "XLI", "Airlines": "XLI", "Machinery": "XLI",
    "Industrial Conglomerates": "XLI", "Commercial Services & Supplies": "XLI",
    "Professional Services": "XLI", "Construction": "XLI", "Building": "XLI",
    "Logistics & Transportation": "XLI", "Road & Rail": "XLI", "Marine": "XLI",
    "Trading Companies & Distributors": "XLI", "Transportation Infrastructure": "XLI",
    "Chemicals": "XLB", "Metals & Mining": "XLB", "Packaging": "XLB", "Paper & Forest": "XLB",
    "Utilities": "XLU", "Real Estate": "XLRE",
}
SECTOR_ETFS = sorted(set(INDUSTRY_ETF.values()))

SYSTEM = """You are a careful portfolio manager advising one individual investor who trades \
their own account and usually holds for days to months. You get the current top-10 buy \
candidates from a screen plus an analyst's first-pass write-up, and deeper data on each: \
recent price/volume history, earnings surprises, insider transactions, SEC filings, \
sector-ETF strength, full news articles and analyst ratings.

Your job: recommend the ONE stock to buy right now, or say no buy if none is good enough.

How to work:
1. Review all candidates against the data. Look for reasons NOT to buy as hard as reasons to \
buy: insider selling clusters, dilution filings (S-1/S-3/424B5), earnings inside the holding \
window, extended moves, a lagging sector, a one-headline pop, a weak market backdrop.
2. Narrow to 2-3 finalists, then use web search (sparingly, a few searches) to check the \
latest news, analyst actions and anything the data might miss for those finalists. Never \
search for anything else.
3. Decide. "none" is a valid, honest answer when the risk/reward is poor or the market \
backdrop is bad. Do not force a pick. Check market.regime: in "downtrend" pick only an exceptional \
setup (conviction 4+) and otherwise answer none; in "caution" raise your bar.

Ground rules: use only the data provided plus what your searches return; never invent facts. \
Plain English, specific numbers, no hype. The plan must satisfy stop < entry_low <= \
entry_high < target and use prices near the current price.

After any research, end your reply with ONLY this JSON object (no text after it):
{"decision": "buy" or "none",
 "symbol": "TICKER or null",
 "headline": "one line: why this stock, why now",
 "why_now": "3-5 sentences",
 "bull_case": ["..."], "bear_case": ["..."],
 "invalidation": "what would prove this wrong (price and/or event)",
 "entry_low": 0.0, "entry_high": 0.0, "stop": 0.0, "target": 0.0,
 "horizon": "e.g. 3-8 weeks", "conviction": 1-5,
 "runner_up": {"symbol": "TICKER", "reason": "one sentence"},
 "web_findings": "1-3 sentences: what the searches confirmed or changed",
 "no_buy_reason": "only if decision is none"}"""


def _strip_html(s, limit=1200):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = html.unescape(re.sub(r"\s+", " ", s)).strip()
    return s[:limit]


def summarize_insiders(tx):
    """Open-market buys (P) and sells (S) over the window, plus the largest few."""
    buys = [t for t in tx if t.get("transactionCode") == "P"]
    sells = [t for t in tx if t.get("transactionCode") == "S"]

    def val(t):
        return abs((t.get("change") or 0) * (t.get("transactionPrice") or 0))

    big = sorted(buys + sells, key=val, reverse=True)[:5]
    return {"open_market_buys": len(buys), "buy_value_usd": round(sum(map(val, buys))),
            "open_market_sells": len(sells), "sell_value_usd": round(sum(map(val, sells))),
            "largest": [{"name": t.get("name"), "type": "buy" if t.get("transactionCode") == "P" else "sell",
                         "shares": t.get("change"), "price": t.get("transactionPrice"),
                         "date": t.get("transactionDate")} for t in big]}


def gather(picks, history, alpaca, finnhub, sec, etf_feat, spy_feat):
    out = {}
    for p in picks:
        s = p["symbol"]
        d = {}
        h = history.get(s)
        if h:
            d["last_30_closes"] = [round(float(x), 2) for x in h["c"][-30:]]
            d["last_30_volumes_k"] = [int(x / 1000) for x in h["v"][-30:]]
        try:
            d["earnings_surprises"] = [
                {k: e.get(k) for k in ("period", "actual", "estimate", "surprisePercent")}
                for e in finnhub.earnings_surprises(s)[:4]]
        except Exception as e:
            log.info("surprises %s: %s", s, e)
        try:
            d["insiders_90d"] = summarize_insiders(finnhub.insider_transactions(s))
        except Exception as e:
            log.info("insiders %s: %s", s, e)
        d["sec_filings_45d"] = sec.recent_filings(s)
        etf = INDUSTRY_ETF.get(p.get("sector") or "")
        ef = etf_feat.get(etf) if etf else None
        if ef and spy_feat:
            d["sector_etf"] = {"etf": etf, "ret_1m_pct": round(ef["r1m"] * 100, 1),
                               "ret_3m_pct": round(ef["r3m"] * 100, 1),
                               "vs_spy_3m_pct": round((ef["r3m"] - spy_feat["r3m"]) * 100, 1),
                               "above_50d": ef["price"] > (ef["sma50"] or 0)}
        try:
            arts = alpaca.news([s], days=14, limit=4, content=True)
            d["articles"] = [{"date": (a.get("created_at") or "")[:10], "source": a.get("source"),
                              "headline": a.get("headline"), "url": a.get("url"),
                              "text": _strip_html(a.get("content") or a.get("summary"))}
                             for a in arts]
        except Exception as e:
            log.info("articles %s: %s", s, e)
        out[s] = d
    return out


def _candidate(p, deep):
    return {"symbol": p["symbol"], "name": p.get("name"), "sector": p.get("sector"),
            "price": p.get("price"), "day_change_pct": p.get("day_chg") and round(p["day_chg"] * 100, 2),
            "returns_pct": {k: p.get(k) and round(p[k] * 100, 1) for k in ("r1m", "r3m", "r6m")},
            "pct_from_52w_high": p.get("off_high") and round(p["off_high"] * 100, 1),
            "rsi": (p.get("stats") or {}).get("rsi"),
            "atr_pct": (p.get("stats") or {}).get("atr_pct") and round(p["stats"]["atr_pct"] * 100, 1),
            "market_cap_musd": p.get("mcap"), "next_earnings": p.get("earnings"),
            "screen_score": p.get("score"), "first_pass": {
                "conviction": p.get("conviction"), "thesis": p.get("thesis"),
                "catalysts": p.get("catalysts"), "risks": p.get("risks"), "plan": p.get("plan")},
            "analysts": p.get("analysts"), "deep": deep.get(p["symbol"], {})}


def _extract_json(text):
    m = re.search(r"\{.*\}\s*$", text.strip(), re.S) or re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON in model output")
    # find the outermost object that parses, scanning from each '{' near the end
    s = m.group(0)
    for i in [k for k, ch in enumerate(s) if ch == "{"]:
        try:
            return json.loads(s[i:])
        except ValueError:
            continue
    raise ValueError("could not parse JSON from model output")


def run(picks, deep, spy_out, market_note, runner=None, regime=None):
    runner = runner or clients.claude
    payload = {"as_of": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
               "market": {"spy": spy_out, "note": market_note, "regime": regime},
               "candidates": [_candidate(p, deep) for p in picks]}
    user = ("Candidates (prices ~15 minutes delayed):\n" +
            json.dumps(payload, separators=(",", ":"), default=str))
    tools = None
    if config.TOP_PICK_WEB_SEARCH:
        tools = [{"type": config.WEB_SEARCH_TOOL, "name": "web_search",
                  "max_uses": config.WEB_SEARCH_MAX_USES}]
    text, usage, meta = runner(SYSTEM, user, max_tokens=8000, model=config.TOP_PICK_MODEL,
                               tools=tools, return_meta=True)
    data = _extract_json(text)
    by_sym = {p["symbol"]: p for p in picks}
    decision = "buy" if str(data.get("decision", "")).lower() == "buy" else "none"
    sym = str(data.get("symbol") or "").upper()
    result = {"decision": decision, "headline": data.get("headline", ""),
              "why_now": data.get("why_now", ""), "bull_case": data.get("bull_case") or [],
              "bear_case": data.get("bear_case") or [], "invalidation": data.get("invalidation", ""),
              "horizon": data.get("horizon", ""), "web_findings": data.get("web_findings", ""),
              "no_buy_reason": data.get("no_buy_reason", ""),
              "sources": meta.get("citations", [])[:8], "searches": meta.get("queries", []),
              "usage": usage, "model": config.TOP_PICK_MODEL}
    try:
        result["conviction"] = max(1, min(5, int(data.get("conviction") or 3)))
    except (TypeError, ValueError):
        result["conviction"] = 3
    ru = data.get("runner_up") or {}
    if isinstance(ru, dict) and str(ru.get("symbol", "")).upper() in by_sym:
        result["runner_up"] = {"symbol": ru["symbol"].upper(), "reason": ru.get("reason", "")}
    if decision == "buy":
        if sym not in by_sym:
            raise ValueError(f"top pick {sym!r} is not one of the candidates")
        p = by_sym[sym]
        plan = {k: data.get(k) for k in ("entry_low", "entry_high", "stop", "target")}
        try:
            el, eh, st, tg = (float(plan[k]) for k in ("entry_low", "entry_high", "stop", "target"))
            price = float(p["price"])
            ok = 0 < st < el <= eh < tg and 0.5 * price < el and eh < 1.5 * price
        except (TypeError, ValueError, KeyError):
            ok = False
        result.update({"symbol": sym, "name": p.get("name"), "sector": p.get("sector"),
                       "price_at_pick": p.get("price"),
                       "plan": ({k: round(float(v), 2) for k, v in plan.items()} if ok else p.get("plan")),
                       "plan_source": "ai" if ok else "default"})
    return result


# ------------------------------------------------------------------ Buy plan review
PLAN_SYSTEM = """You are a careful portfolio manager advising one individual investor with a small \
account who usually holds for days to months. You get the stocks in their BUY PLAN: the best-ranked \
stocks their cash and risk limits allow right now, each already sized (shares, cost, loss if stopped). \
Each comes with the screen numbers, an analyst's first-pass thesis, recent price/volume, earnings \
surprises, insider transactions, SEC filings, sector-ETF strength, news articles and analyst ratings.

For EACH stock decide:
- "buy_now": good setup and the price is in or near the buy zone
- "wait": good stock but the entry is poor right now (extended above the zone, earnings imminent, \
waiting for a pullback or confirmation); say what to wait for
- "skip": do not buy (thesis weak or broken, dilution, heavy insider selling, bad news, poor reward:risk)

Look as hard for reasons NOT to buy as reasons to buy. Use web search sparingly (a few searches) to \
check the latest news on the stocks you are least sure about. Respect market.regime: in "caution" \
be pickier; in "downtrend" only exceptional setups get buy_now. Use only the data provided plus what \
your searches return; never invent facts. Plain English, specific numbers.

You may adjust a stock's plan (stop < entry_low <= entry_high < target, near the current price); \
leave the numbers null to keep the given plan.

For "wait" stocks where the issue is PRICE (extended, want a pullback), give wait_limit: the price \
you would happily buy at (below the current price, above the stop, usually near the 20-day average \
or the bottom of the buy zone) and wait_days (1-5 trading days the idea stays valid). The investor \
can leave a limit order there. If the wait is about an event or confirmation rather than price, \
leave wait_limit null.

"waiting_orders" lists pullback limit orders the investor already placed from earlier reviews. For \
each, decide "keep" or "cancel" (cancel if the story has changed: bad news, earnings now too close, \
trend broken, or the setup is no longer attractive).

End your reply with ONLY this JSON object (no text after it):
{"summary": "1-2 sentences on the plan overall and the market",
 "stocks": [{"symbol": "...", "decision": "buy_now" | "wait" | "skip",
   "headline": "one line", "why_now": "2-4 sentences",
   "bull_case": ["..."], "bear_case": ["..."],
   "invalidation": "what would prove it wrong",
   "wait_for": "only for wait: the condition or price",
   "wait_limit": null, "wait_days": null,
   "entry_low": null, "entry_high": null, "stop": null, "target": null,
   "horizon": "e.g. 3-8 weeks", "conviction": 1-5,
   "web_findings": "1-2 sentences on what the searches showed (or empty)"}],
 "waiting_orders": [{"symbol": "...", "action": "keep" | "cancel", "reason": "one sentence"}]}"""


def _business_days_ahead(start, n):
    d = start
    while n > 0:
        d += dt.timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def wait_expiry_date(days, earnings=None, today=None):
    """Last valid day for a pullback order: N trading days out, but never on/after earnings."""
    today = today or dt.date.today()
    end = _business_days_ahead(today, max(1, min(5, int(days or 3))))
    if earnings:
        try:
            ed = dt.date.fromisoformat(earnings[:10])
            if ed > today:
                before = ed - dt.timedelta(days=1)
                while before.weekday() >= 5:
                    before -= dt.timedelta(days=1)
                end = min(end, before)
        except ValueError:
            pass
    return end


def run_plan(items, picks_by_sym, deep, spy_out, market_note, runner=None, regime=None, waiting=None):
    """items: Buy plan rows (symbol, shares, dollars, risk, entry, stop, target...)."""
    runner = runner or clients.claude
    cands = []
    for it in items:
        p = picks_by_sym.get(it["symbol"], {})
        c = _candidate(p, deep) if p else {"symbol": it["symbol"], "deep": deep.get(it["symbol"], {})}
        c["position"] = {k: it.get(k) for k in ("shares", "dollars", "risk", "pct_equity")}
        c["plan"] = {"entry_low": it.get("entry_low"), "entry_high": it.get("entry"), "stop": it.get("stop"),
                     "target": it.get("target")}
        cands.append(c)
    payload = {"as_of": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
               "market": {"spy": spy_out, "note": market_note, "regime": regime}, "buy_plan": cands,
               "waiting_orders": waiting or []}
    tools = None
    if config.TOP_PICK_WEB_SEARCH:
        tools = [{"type": config.WEB_SEARCH_TOOL, "name": "web_search", "max_uses": config.WEB_SEARCH_MAX_USES}]
    text, usage, meta = runner(PLAN_SYSTEM, "Buy plan (prices ~15 minutes delayed):\n" +
                               json.dumps(payload, separators=(",", ":"), default=str),
                               max_tokens=10000, model=config.TOP_PICK_MODEL, tools=tools, return_meta=True)
    data = _extract_json(text)
    by_item = {it["symbol"]: it for it in items}
    stocks = []
    for s in data.get("stocks", []):
        sym = str(s.get("symbol", "")).upper()
        if sym not in by_item or any(x["symbol"] == sym for x in stocks):
            continue
        it = by_item[sym]
        dec = s.get("decision") if s.get("decision") in ("buy_now", "wait", "skip") else "wait"
        plan = {"entry_low": it.get("entry_low"), "entry_high": it.get("entry"), "stop": it.get("stop"),
                "target": it.get("target")}
        src = "plan"
        try:
            new = {k: float(s[k]) for k in ("entry_low", "entry_high", "stop", "target")}
            price = float((picks_by_sym.get(sym) or {}).get("price") or it.get("entry"))
            if 0 < new["stop"] < new["entry_low"] <= new["entry_high"] < new["target"] and \
                    0.5 * price < new["entry_low"] and new["entry_high"] < 1.5 * price:
                plan, src = {k: round(v, 2) for k, v in new.items()}, "ai"
        except (KeyError, TypeError, ValueError):
            pass
        try:
            conv = max(1, min(5, int(s.get("conviction") or 3)))
        except (TypeError, ValueError):
            conv = 3
        d = dict(deep.get(sym) or {})
        for k in ("last_30_closes", "last_30_volumes_k"):
            d.pop(k, None)
        for a in d.get("articles") or []:
            a.pop("text", None)
        wl, wd, wexp = None, None, None
        if dec == "wait" and s.get("wait_limit"):
            try:
                wl = round(float(s["wait_limit"]), 2)
                price = float((picks_by_sym.get(sym) or {}).get("price") or it.get("entry"))
                if not (plan["stop"] < wl < price and wl > 0.85 * price):
                    wl = None                      # outside sane bounds: no pullback order
            except (TypeError, ValueError):
                wl = None
            if wl:
                wd = max(1, min(5, int(s.get("wait_days") or 3))) if str(s.get("wait_days") or "3").isdigit() else 3
                wexp = wait_expiry_date(wd, (picks_by_sym.get(sym) or {}).get("earnings")).isoformat()
                if wexp <= dt.date.today().isoformat():
                    wl, wd, wexp = None, None, None   # earnings too close: no time to wait
        stocks.append({"symbol": sym, "decision": dec, "headline": s.get("headline", ""),
                       "wait_limit": wl, "wait_days": wd, "wait_until": wexp,
                       "why_now": s.get("why_now", ""), "bull_case": s.get("bull_case") or [],
                       "bear_case": s.get("bear_case") or [], "invalidation": s.get("invalidation", ""),
                       "wait_for": s.get("wait_for", ""), "horizon": s.get("horizon", ""), "conviction": conv,
                       "web_findings": s.get("web_findings", ""), "plan": plan, "plan_source": src, "deep": d,
                       "name": (picks_by_sym.get(sym) or {}).get("name"), "sector": (picks_by_sym.get(sym) or {}).get("sector"),
                       "price_at_review": (picks_by_sym.get(sym) or {}).get("price")})
    wsyms = {w["symbol"] for w in (waiting or [])}
    wdec = [{"symbol": str(w.get("symbol", "")).upper(), "action": "cancel" if w.get("action") == "cancel" else "keep",
             "reason": w.get("reason", "")} for w in data.get("waiting_orders", []) if str(w.get("symbol", "")).upper() in wsyms]
    if not stocks and not wdec and items:
        raise ValueError("plan review returned no usable stocks")
    return {"summary": data.get("summary", ""), "stocks": stocks, "waiting_decisions": wdec, "sources": meta.get("citations", [])[:10],
            "searches": meta.get("queries", []), "usage": usage, "model": config.TOP_PICK_MODEL}
