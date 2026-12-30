"""Side-by-side comparison of each holding with alternatives, using the same numbers for all.

Alternatives for a holding: the current top 10 and Top Pick (already reviewed by Claude) plus the
3 best-scoring stocks in the holding's own industry (screen numbers only, marked 'not reviewed').
Built from cached scan data, so it costs nothing to refresh."""
from . import scoring


def _metrics(sym, f, score, plan, stop, target, earnings):
    price = f["price"] if f else None
    m = {"symbol": sym, "price": price and round(price, 2), "score": score,
         "r1m": f and f.get("r1m"), "r3m": f and f.get("r3m"), "rsi": f and f.get("rsi") and round(f["rsi"]),
         "atr_pct": f and f.get("atr_pct"), "off_high": f and f.get("off_high"),
         "above_50d": bool(f and f.get("sma50") and price > f["sma50"]),
         "above_200d": bool(f and f.get("sma200") and price > f["sma200"]),
         "earnings": earnings, "stop": stop, "target": target}
    if price and stop and target and price > stop and target > price:
        m["upside"] = target / price - 1
        m["downside"] = stop / price - 1
        m["rr_now"] = round((target - price) / (price - stop), 2)
    return m


def build(engine, positions):
    st = engine.get_state()
    picks = st.get("picks") or []
    tp = st.get("top_pick") or {}
    rows = getattr(engine, "scored_rows", []) or []
    by_row = {r["symbol"]: r for r in rows}
    held = {p["symbol"] for p in positions}
    swaps = {h["symbol"]: h for h in ((st.get("swaps") or {}).get("holdings") or [])}

    def score_of(sym, f):
        if sym in by_row:
            return by_row[sym]["score"]
        if not f or not rows:
            return None
        tmp = [{"symbol": r["symbol"], "f": r["f"]} for r in rows] + [{"symbol": sym, "f": f}]
        scoring.score(tmp, engine.earnings_soon())
        return next(r["score"] for r in tmp if r["symbol"] == sym)

    vetted = []
    for i, p in enumerate(picks):
        if p["symbol"] in held:
            continue
        f = by_row.get(p["symbol"], {}).get("f") or engine.features_for(p["symbol"])
        plan = p.get("plan") or {}
        m = _metrics(p["symbol"], f, by_row.get(p["symbol"], {}).get("score", p.get("score")), plan,
                     plan.get("stop"), plan.get("target"), p.get("earnings"))
        m.update(name=p.get("name"), sector=p.get("sector"), source=f"Top 10 #{p.get('rank', i + 1)}",
                 reviewed=True, conviction=p.get("conviction"), thesis=p.get("thesis"),
                 analysts=p.get("analysts"), plan=plan)
        if tp.get("decision") == "buy" and tp.get("symbol") == p["symbol"]:
            m["source"] = "Top Pick"
        vetted.append(m)
    if tp.get("decision") == "buy" and tp.get("symbol") not in held and tp.get("symbol") not in {v["symbol"] for v in vetted}:
        f = engine.features_for(tp["symbol"])
        plan = tp.get("plan") or {}
        m = _metrics(tp["symbol"], f, score_of(tp["symbol"], f), plan, plan.get("stop"), plan.get("target"), None)
        m.update(name=tp.get("name"), sector=tp.get("sector"), source="Top Pick", reviewed=True,
                 conviction=tp.get("conviction"), thesis=tp.get("why_now"), plan=plan)
        vetted.append(m)

    out = []
    for p in positions:
        sym = p["symbol"]
        f = engine.features_for(sym)
        stop = (p.get("stop") or {}).get("price")
        target = (p.get("target") or {}).get("price")
        hm = _metrics(sym, f, score_of(sym, f), None, stop, target, engine.earnings.get(sym))
        sector = (by_row.get(sym) or {}).get("sector") or (engine.profiles.get(sym) or {}).get("sector")
        hm.update(source="Held", sector=sector, shares=p["qty"], avg=p["avg"], pl_pct=p["pl_pct"],
                  gain_R=p.get("gain_R"), price=p["price"])
        if p["price"] and stop and target and p["price"] > stop and target > p["price"]:
            hm["upside"] = target / p["price"] - 1
            hm["downside"] = stop / p["price"] - 1
            hm["rr_now"] = round((target - p["price"]) / (p["price"] - stop), 2)
        peers = []
        taken = held | {v["symbol"] for v in vetted}
        if sector:
            for r in scoring.drop_most_volatile(rows):   # sorted best score first; calmest 80% only
                if r.get("sector") == sector and r["symbol"] not in taken:
                    plan = r.get("plan") or scoring.levels(r["f"])
                    m = _metrics(r["symbol"], r["f"], r["score"], plan, plan["stop"], plan["target"],
                                 engine.earnings.get(r["symbol"]))
                    m.update(name=r.get("name"), sector=sector, source="Same industry", reviewed=False,
                             flags=r.get("flags"), plan=plan)
                    peers.append(m)
                    if len(peers) >= 3:
                        break
        out.append({"symbol": sym, "holding": hm, "candidates": vetted + peers,
                    "ai": swaps.get(sym)})
    return out
