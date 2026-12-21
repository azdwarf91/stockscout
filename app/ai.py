"""Turns the quant shortlist + fundamentals/news into a ranked top 10 with reasons."""
import json
import logging
import re

from . import clients, config, scoring

log = logging.getLogger("ai")

SYSTEM = """You are an equity analyst helping one individual investor find stocks to BUY for a \
holding period of days to months (occasionally intraday). You receive a shortlist of US stocks \
that already passed a liquidity/quality filter and a momentum-and-trend screen, plus recent \
news, analyst ratings, fundamentals and a default ATR-based trade plan for each.

Pick the 10 best buy candidates right now and rank them 1-10. Prefer: strong relative trend \
backed by a real catalyst or improving fundamentals; reasonable entry (not wildly extended); \
clear invalidation level. Avoid crowding one theme. You may adjust the default entry/stop/target \
if the data justifies it (e.g. a nearby moving average or 52-week high), but stop < entry_low <= \
entry_high < target must hold, and say why if you change them.

Rules:
- Use ONLY the data provided. Never invent news, numbers or events. If news is thin, say the \
case is mainly technical.
- Mention material risks, especially earnings dates inside the holding window, extended moves \
and high volatility.
- Plain English, specific, no hype. 2-3 sentence thesis; at most 2 catalysts and 2 risks, each under 12 words (keep it short: \
write-ups are paid per word).
- conviction: 1 (marginal) to 5 (high).
- The investor's account is small. Each candidate has "fits_account": false means even one share \
risks more than the account's per-trade limit (or costs more than its one-stock limit), so it can \
never be bought here. Make at least 7 of your 10 picks stocks with fits_account true, as long as \
that many are worth buying; do not pad the list with weak ones to reach 7. Judge them on the same \
merits; being affordable is not a reason to like a stock. Don't mention affordability or any \
field name (like fits_account) in the write-up; the page already says when a stock is too expensive.
- Respect the market regime given with SPY: in "caution" be pickier and lower conviction; in \
"downtrend" cap conviction at 3 and say in market_note that breakouts fail more often now.

Return ONLY a JSON object, no prose before or after:
{"market_note": "<one sentence on the overall tape, based on the SPY data given>",
 "picks": [{"symbol": "...", "rank": 1, "conviction": 4,
   "thesis": "...", "catalysts": ["..."], "risks": ["..."],
   "entry_low": 0.0, "entry_high": 0.0, "stop": 0.0, "target": 0.0,
   "horizon": "e.g. 2-6 weeks"}]}"""


def _fmt_pct(x):
    return None if x is None else round(x * 100, 1)


def build_packet(shortlist, spy, enrich):
    items = []
    for r in shortlist:
        f, sym = r["f"], r["symbol"]
        e = enrich.get(sym, {})
        m = e.get("metrics") or {}
        items.append({
            "symbol": sym, "name": r.get("name"), "sector": r.get("sector"),
            "market_cap_musd": r.get("mcap"),
            "quant_score": r["score"], "flags": r["flags"],
            "price": round(f["price"], 2), "day_change_pct": _fmt_pct(f["day_chg"]),
            "ret_pct": {"1w": _fmt_pct(f["r1w"]), "1m": _fmt_pct(f["r1m"]),
                        "3m": _fmt_pct(f["r3m"]), "6m": _fmt_pct(f["r6m"])},
            "pct_below_52w_high": _fmt_pct(-f["off_high"]),
            "sma20": round(f["sma20"], 2), "sma50": f["sma50"] and round(f["sma50"], 2),
            "sma200": f["sma200"] and round(f["sma200"], 2),
            "rsi14": round(f["rsi"]), "atr_pct": _fmt_pct(f["atr_pct"]),
            "updown_volume_ratio_50d": round(f["updown"], 2),
            "today_volume_vs_normal": f.get("vol_ratio") and round(f["vol_ratio"], 2),
            "next_earnings": e.get("earnings"),
            "fundamentals": {k: m.get(k) for k in (
                "peTTM", "peBasicExclExtraTTM", "psTTM", "revenueGrowthTTMYoy",
                "revenueGrowthQuarterlyYoy", "epsGrowthTTMYoy", "epsGrowthQuarterlyYoy",
                "netProfitMarginTTM", "roeTTM", "beta") if m.get(k) is not None},
            "analysts": e.get("recommendation"),
            "news_7d": [n["headline"] for n in (e.get("news") or [])[:6]],
            "default_plan": r["plan"],
            "fits_account": r.get("fits_account", True),
        })
    spy_txt = None
    if spy:
        spy_txt = {"price": round(spy["price"], 2), "day_change_pct": _fmt_pct(spy["day_chg"]),
                   "ret_1m_pct": _fmt_pct(spy["r1m"]), "ret_3m_pct": _fmt_pct(spy["r3m"]),
                   "above_50d": spy["price"] > (spy["sma50"] or 0),
                   "above_200d": spy["price"] > (spy["sma200"] or 0),
                   "regime": (scoring.regime(spy) or {}).get("level")}
    return {"spy": spy_txt, "candidates": items}


def _extract_json(text):
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON in model output")
    return json.loads(m.group(0))


def _valid_plan(p, price):
    try:
        el, eh, st, tg = (float(p[k]) for k in ("entry_low", "entry_high", "stop", "target"))
    except (KeyError, TypeError, ValueError):
        return False
    return 0 < st < el <= eh < tg and 0.5 * price < el and eh < 1.5 * price


def run(shortlist, spy, enrich):
    packet = build_packet(shortlist, spy, enrich)
    user = ("Today's shortlist (prices are ~15 minutes delayed):\n" +
            json.dumps(packet, separators=(",", ":"), default=str))
    text, usage = clients.claude(SYSTEM, user, max_tokens=10000)   # 10 picks with full write-ups
    data = clients.parse_json(text, runner=clients.claude, model=config.LIGHT_REVIEW_MODEL, require="picks")
    by_sym = {r["symbol"]: r for r in shortlist}
    picks = []
    for p in data.get("picks", []):
        sym = str(p.get("symbol", "")).upper()
        if sym not in by_sym or any(x["symbol"] == sym for x in picks):
            continue  # ignore anything not in the shortlist (no hallucinated tickers)
        base = by_sym[sym]
        plan = {k: p.get(k) for k in ("entry_low", "entry_high", "stop", "target")}
        plan_source = "ai"
        if not _valid_plan(plan, base["f"]["price"]):
            plan, plan_source = base["plan"], "default"
        picks.append({"symbol": sym, "conviction": int(p.get("conviction") or 3),
                      "thesis": p.get("thesis", ""), "catalysts": p.get("catalysts") or [],
                      "risks": p.get("risks") or [], "horizon": p.get("horizon", ""),
                      "plan": {k: round(float(v), 2) for k, v in plan.items()},
                      "plan_source": plan_source})
        if len(picks) >= config.TOP_N:
            break
    if len(picks) < 5:
        raise ValueError(f"model returned only {len(picks)} usable picks")
    return {"market_note": data.get("market_note", ""), "picks": picks, "usage": usage}
