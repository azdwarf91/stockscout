"""Suggested position size: how many shares to buy, given the account, what's already at risk,
how good the setup is and the market backdrop. Plain math, shown step by step. A suggestion only.

Method: risk a fixed slice of the account (RISK_PER_TRADE_PCT) between the buy price and the stop,
scaled by setup quality, then apply caps: one-stock limit, total open risk, cash (minus a reserve,
minus cash already promised to pending buys) and industry concentration."""
import datetime as dt
import math

from . import config

CONVICTION = {5: 1.25, 4: 1.0, 3: 0.75, 2: 0.5, 1: 0.0}
REGIME = {"uptrend": 1.0, "caution": 0.75, "downtrend": 0.5}


def _money(x):
    return f"${x:,.2f}"


def account_snapshot(pf):
    """Equity, free cash and risk already committed, from a trading.portfolio() result."""
    a = pf["account"]
    equity = float(a["equity"] or 0)
    cash = float(a["cash"] or 0) + float((pf.get("core") or {}).get("value") or 0)   # idle cash parked in the core fund
    open_risk, notes, sector_value = 0.0, [], {}
    for p in pf["positions"]:
        stop = (p.get("stop") or {}).get("price")
        if stop:
            open_risk += max(0.0, p["avg"] - stop) * p["qty"]       # risk to the money put in
        else:
            open_risk += 0.10 * p["avg"] * p["qty"]
            notes.append(f"{p['symbol']} has no stop; counted as 10% at risk")
    pending_cost, armed_cost, armed_risk = 0.0, 0.0, 0.0
    for o in pf.get("pending") or []:
        qty = float(o.get("qty") or 0) - float(o.get("filled_qty") or 0)
        lim = float(o.get("limit_price") or 0)
        st = (o.get("stop") or {}).get("price")
        risk = qty * (lim - st) if st else 0.10 * qty * lim
        if o.get("armed") and not config.ARMED_RESERVE:
            armed_cost += qty * lim          # held here, not at Alpaca: reserves nothing until sent
            armed_risk += risk
            continue
        pending_cost += qty * lim
        open_risk += risk
    return {"equity": equity, "cash": cash, "open_risk": round(open_risk, 2), "pending_cost": round(pending_cost, 2),
            "armed_cost": round(armed_cost, 2), "armed_risk": round(armed_risk, 2),
            "notes": notes, "positions": pf["positions"]}


def suggest(snap, cand, regime=None, sectors=None, today=None):
    """cand: symbol, entry, stop, conviction, top_pick, reviewed, earnings, horizon_days, sector.
    sectors: {symbol: sector} for held stocks. Returns a dict with shares and the reasoning."""
    today = today or dt.date.today()
    eq = snap["equity"]
    entry, stop = cand.get("entry"), cand.get("stop")
    out = {"symbol": cand["symbol"], "shares": 0, "steps": [], "limits": [], "fits": False}
    if not eq or not entry or not stop or stop >= entry:
        out["why_zero"] = "needs a buy price above the stop"
        return out
    per_share = entry - stop
    base = eq * config.RISK_PER_TRADE_PCT / 100
    steps = [f"{config.RISK_PER_TRADE_PCT:g}% of {_money(eq)} = {_money(base)} risk budget"]

    mult = 1.0
    conv = cand.get("conviction")
    if config.FILL_RISK_BUDGET:
        # fill mode: conviction and market decide the ORDER in the Buy plan, not a smaller size
        if conv == 1:
            mult = 0.0
            steps.append("conviction 1/5: don't buy")
    else:
        m = CONVICTION.get(conv, 0.75) if conv else 0.75
        steps.append(f"conviction {conv}/5 ×{m:g}" if conv else "no AI conviction (screen only) ×0.75")
        mult *= m
        if cand.get("top_pick"):
            mult *= 1.25
            steps.append("Top Pick ×1.25")
        if regime in REGIME and REGIME[regime] != 1.0:
            mult *= REGIME[regime]
            steps.append(f"market {regime} ×{REGIME[regime]:g}")
    if cand.get("reviewed") is False:
        mult *= 0.5
        steps.append("not news-reviewed ×0.5")
    hz = cand.get("horizon_days") or 42
    if cand.get("earnings"):
        try:
            days = (dt.date.fromisoformat(cand["earnings"][:10]) - today).days
            if 0 <= days <= hz:
                mult *= 0.5
                steps.append(f"earnings in {days} days ×0.5")
        except ValueError:
            pass
    mult = min(mult, 1.5)
    risk = base * mult
    if mult == 0:
        out.update(steps=steps, why_zero="conviction too low to buy")
        return out

    room = eq * config.MAX_TOTAL_RISK_PCT / 100 - snap["open_risk"]
    limits = []
    if room < risk:
        limits.append(f"total-risk limit: {_money(max(room, 0))} left of {config.MAX_TOTAL_RISK_PCT:g}% "
                      f"({_money(snap['open_risk'])} already at risk)")
        risk = max(room, 0)
    steps.append(f"= {_money(risk)} to risk ÷ {_money(per_share)} per share (buy {_money(entry)} − stop {_money(stop)})")
    by_risk = math.floor(risk / per_share + 1e-9)

    held_value = sum(p["qty"] * p["price"] for p in snap["positions"] if p["symbol"] == cand["symbol"])
    by_position = math.floor(max(0.0, eq * config.MAX_POSITION_PCT / 100 - held_value) / entry + 1e-9)
    free_cash = snap["cash"] - snap["pending_cost"] - eq * config.CASH_RESERVE_PCT / 100
    by_cash = math.floor(max(0.0, free_cash) / entry + 1e-9)
    caps = {"risk": by_risk, "position": by_position, "cash": by_cash}
    if cand.get("sector") and sectors:
        same = sum(p["qty"] * p["price"] for p in snap["positions"]
                   if sectors.get(p["symbol"]) == cand["sector"] and p["symbol"] != cand["symbol"])
        by_sector = math.floor(max(0.0, eq * config.MAX_SECTOR_PCT / 100 - same - held_value) / entry + 1e-9)
        caps["industry"] = by_sector
    shares = max(0, min(caps.values()))
    labels = {"position": f"one-stock limit {config.MAX_POSITION_PCT:g}% of account ({by_position} shares)",
              "cash": f"cash: {_money(max(free_cash, 0))} free after the {config.CASH_RESERVE_PCT:g}% reserve"
                      + (f" and {_money(snap['pending_cost'])} for pending buys" if snap["pending_cost"] else "")
                      + f" ({by_cash} shares)",
              "industry": f"industry limit {config.MAX_SECTOR_PCT:g}% in {cand.get('sector')} ({caps.get('industry')} shares)"}
    for k, v in caps.items():
        if k != "risk" and v < by_risk:
            limits.append(labels[k])
    out.update(shares=shares, dollars=round(shares * entry, 2), pct_equity=shares * entry / eq,
               risk_dollars=round(shares * per_share, 2), risk_pct=shares * per_share / eq,
               steps=steps, limits=limits, entry=entry, stop=stop, fits=shares >= 1,
               one_share_risk_pct=per_share / eq)
    if shares == 0:
        if caps["risk"] == 0 and room <= 0:
            out["why_zero"] = f"no room: {_money(snap['open_risk'])} already at risk (limit {config.MAX_TOTAL_RISK_PCT:g}%)"
        elif caps["risk"] == 0:
            out["why_zero"] = (f"1 share risks {_money(per_share)} ({per_share / eq * 100:.1f}% of the account), "
                               f"over the {_money(risk)} budget")
        elif caps["cash"] == 0:
            out["why_zero"] = "not enough free cash"
        else:
            out["why_zero"] = limits[-1] if limits else "limits reached"
    return out


def too_expensive(snap, plan):
    """True when this account could never hold even one share within its rules, whatever else it
    owns: one share risks more than the per-trade limit, or costs more than the one-stock limit."""
    eq = snap.get("equity") or 0
    eh, stop = plan.get("entry_high"), plan.get("stop")
    if not (eq and eh and stop and eh > stop):
        return False
    return (eh - stop) > eq * config.RISK_PER_TRADE_PCT / 100 or eh > eq * config.MAX_POSITION_PCT / 100


def suggest_all(pf, state, profiles=None):
    """Suggestions for the Top Pick and each top-10 stock, plus the best one that fits."""
    snap = account_snapshot(pf)
    regime = (state.get("regime") or {}).get("level")
    sectors = {p["symbol"]: (profiles or {}).get(p["symbol"], {}).get("sector") for p in pf["positions"]}
    tp = state.get("top_pick") or {}
    out = {}
    picks = state.get("picks") or []
    rv_all = state.get("plan_review") or {}
    review = ({x["symbol"]: x for x in (rv_all.get("stocks") or [])}
              if rv_all.get("date") in (None, _today_et()) else {})
    for p in picks:
        plan = p.get("plan") or {}
        out[p["symbol"]] = suggest(snap, {
            "symbol": p["symbol"], "entry": plan.get("entry_high"), "stop": plan.get("stop"),
            "conviction": p.get("conviction"), "earnings": p.get("earnings"),
            "top_pick": tp.get("decision") == "buy" and tp.get("symbol") == p["symbol"],
            "horizon_days": _hz(p.get("horizon")), "sector": p.get("sector"), "reviewed": True}, regime, sectors)
        out[p["symbol"]]["too_expensive"] = too_expensive(snap, plan)
        _card_rules(out[p["symbol"]], p, plan, pf, sectors, review)
    if tp.get("decision") == "buy" and tp.get("symbol") and tp["symbol"] not in out:
        plan = tp.get("plan") or {}
        out[tp["symbol"]] = suggest(snap, {
            "symbol": tp["symbol"], "entry": plan.get("entry_high"), "stop": plan.get("stop"),
            "conviction": tp.get("conviction"), "top_pick": True, "horizon_days": _hz(tp.get("horizon")),
            "sector": tp.get("sector"), "reviewed": True}, regime, sectors)
    held = {p["symbol"] for p in pf["positions"]}
    best = next((p["symbol"] for p in picks if p["symbol"] not in held and out.get(p["symbol"], {}).get("fits")), None)
    return {"by_symbol": out, "best_fit": best,
            "account": {"equity": snap["equity"], "open_risk": snap["open_risk"],
                        "open_risk_pct": snap["open_risk"] / snap["equity"] if snap["equity"] else None,
                        "risk_limit_pct": config.MAX_TOTAL_RISK_PCT, "pending_cost": snap["pending_cost"],
                        "armed_cost": snap.get("armed_cost"), "armed_risk": snap.get("armed_risk"),
                        "notes": snap["notes"]},
            "settings": {"risk_pct": config.RISK_PER_TRADE_PCT, "max_position_pct": config.MAX_POSITION_PCT,
                         "max_total_risk_pct": config.MAX_TOTAL_RISK_PCT, "cash_reserve_pct": config.CASH_RESERVE_PCT}}


def _card_rules(z, p, plan, pf, sectors, review):
    """Make a top-10 card's size agree with the Buy plan: a stock the plan would not buy right now
    gets 0 shares and the plan's reason (waiting order, one stock per industry, today's review,
    or the reward:risk rule before the review)."""
    sym = p["symbol"]
    held = {x["symbol"] for x in pf["positions"]}
    if not z.get("shares") and not (sym in held and not z.get("too_expensive")):
        return
    why, wait = None, None
    if sym in held:
        why = "you already own it (the Buy plan doesn't add to a holding)"
    elif any(o.get("symbol") == sym for o in pf.get("pending") or []):
        why = "a buy order for it is already waiting"
    elif sym not in held and p.get("sector"):
        owner = next((h for h, sec in sectors.items() if sec and sec == p["sector"] and h != sym), None)
        if owner:
            why = f"one stock per industry, and you already own {owner} ({p['sector']})"
    if not why and sym in review:
        d = review[sym].get("decision")
        if d == "skip":
            why = "Claude's review today says skip"
        elif d == "wait":
            wait = review[sym].get("wait_limit")
            why = "Claude's review today says wait" + (f" for a pullback to ${float(wait):.2f}" if wait else "")
    elif not why:
        c = {"symbol": sym, "price": p.get("price"), "earnings": p.get("earnings"),
             "atr_pct": (p.get("stats") or {}).get("atr_pct") or p.get("atr_pct")}
        rv, _plan, fail = rule_check(c, plan)
        if fail:
            why = f"reward:risk is under {config.MIN_REWARD_RISK:g}:1 at the buy price"
        elif rv and rv.get("decision") == "wait":
            wait = rv.get("wait_limit")
            why = (f"reward:risk is under {config.MIN_REWARD_RISK:g}:1 at the top of the buy zone; "
                   f"the Buy plan would wait for a pullback to ${wait:.2f}")
    if why:
        z.update(shares=0, fits=False, why_zero=why, plan_blocked=True)
        if wait:
            z["wait_limit"] = wait


def _hz(text):
    from .exits import horizon_days
    return horizon_days(text)


PAUSE_TEXT = ("The S&P 500 is in a downtrend, so new buys are paused and the plan stays in cash. In a 6-year "
              "backtest, buys made in downtrend weeks lost money on average (-0.24R per trade), the worst of any "
              "market condition. Your current positions keep their stops. Buying resumes automatically when "
              "the market recovers.")


def rule_check(c, plan):
    """Before Claude has reviewed a stock today, hold it to the same rules the review enforces:
    stop at least MIN_STOP_ATR daily ranges below the buy price, and reward:risk of at least
    MIN_REWARD_RISK at the buy price. Returns (review-like dict or None, plan, skip_reason)."""
    from . import toppick
    price = c.get("price") or plan.get("entry_high")
    atr = (c.get("atr_pct") or 0) * (price or 0) or None
    if not (price and plan.get("entry_high") and plan.get("stop") and plan.get("target")):
        return None, plan, None
    dec, newplan, wl, notes = toppick.apply_guardrails("buy_now", plan, price, atr)
    if not notes:
        return None, newplan, None
    if dec == "wait":
        if not wl:
            return None, newplan, "fails the reward:risk rule and no sensible pullback price"
        until = toppick.wait_expiry_date(3, c.get("earnings"), dt.date.today())
        return ({"decision": "wait", "rule": True, "wait_limit": wl, "wait_until": until.isoformat() if until else None,
                 "wait_for": f"a pullback to ${wl:.2f} (rule, before Claude's review)",
                 "headline": " ".join(notes), "plan": newplan, "plan_source": "rules"}, newplan, None)
    return ({"decision": "buy_now", "rule": True, "headline": " ".join(notes), "plan": newplan,
             "plan_source": "rules"}, newplan, None)


def _today_et():
    # the review is dated in New York time; the server clock is UTC, which flips to "tomorrow" at 4pm PT
    from zoneinfo import ZoneInfo
    return dt.datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def buy_plan(pf, state, profiles=None):
    """The best set of new positions the account can open right now: Top Pick first, then the top 10
    in rank order, each sized with the normal rules after subtracting what earlier picks use.
    One stock per industry. Suggestions only."""
    snap = account_snapshot(pf)
    eq = snap["equity"]
    regime = (state.get("regime") or {}).get("level")
    sectors = {p["symbol"]: (profiles or {}).get(p["symbol"], {}).get("sector") for p in pf["positions"]}
    held = {p["symbol"] for p in pf["positions"]} | {o["symbol"] for o in pf.get("pending") or []}
    used_sectors = {s for s in sectors.values() if s}
    tp = state.get("top_pick") or {}
    picks = state.get("picks") or []
    order = []
    if tp.get("decision") == "buy" and tp.get("symbol"):
        same = next((p for p in picks if p["symbol"] == tp["symbol"]), {})
        order.append({"symbol": tp["symbol"], "label": "Top Pick", "plan": tp.get("plan") or same.get("plan") or {},
                      "conviction": tp.get("conviction"), "top_pick": True, "earnings": same.get("earnings"),
                      "horizon": tp.get("horizon"), "sector": tp.get("sector") or same.get("sector"),
                      "name": tp.get("name")})
    for i, p in enumerate(picks):
        if any(o["symbol"] == p["symbol"] for o in order):
            continue
        order.append({"symbol": p["symbol"], "label": f"#{p.get('rank', i + 1)}", "plan": p.get("plan") or {},
                      "conviction": p.get("conviction"), "earnings": p.get("earnings"), "horizon": p.get("horizon"),
                      "sector": p.get("sector"), "name": p.get("name"), "price": p.get("price"),
                      "atr_pct": (p.get("stats") or {}).get("atr_pct") or p.get("atr_pct")})

    rv_all = state.get("plan_review") or {}
    today = _today_et()
    review = {x["symbol"]: x for x in (rv_all.get("stocks") or [])} if rv_all.get("date") in (None, today) else {}
    has_rv = bool(rv_all.get("at")) and rv_all.get("date") in (None, today)   # today's review, even if it had no stocks
    free0 = snap["cash"] - snap["pending_cost"] - eq * config.CASH_RESERVE_PCT / 100
    room0 = eq * config.MAX_TOTAL_RISK_PCT / 100 - snap["open_risk"]
    if eq <= 0:
        return {"free_cash": 0, "risk_room": 0, "items": [], "skipped": [], "leftover_cash": 0, "risk_after": 0,
                "equity": eq, "reserve": 0, "review_at": None, "review_summary": None, "review_sources": None}
    if regime == "downtrend" and config.PAUSE_BUYS_IN_DOWNTREND:
        return {"paused": PAUSE_TEXT, "free_cash": round(max(free0, 0), 2), "risk_room": round(max(room0, 0), 2),
                "items": [], "skipped": [{"symbol": c["symbol"], "label": c["label"],
                                          "reason": "market downtrend: new buys paused"}
                                         for c in order if c["symbol"] not in held],
                "leftover_cash": round(max(free0, 0), 2), "risk_after": round(snap["open_risk"], 2), "equity": eq,
                "reserve": round(eq * config.CASH_RESERVE_PCT / 100, 2), "review_at": None,
                "review_summary": None, "review_sources": None}
    if config.FILL_RISK_BUDGET:
        return _fill_plan(order, held, used_sectors, review, snap, eq, free0, room0, rv_all)
    items, skipped = [], []
    sim = dict(snap, positions=list(snap["positions"]))
    for c in order:
        sym = c["symbol"]
        if sym in held:
            skipped.append({"symbol": sym, "label": c["label"], "reason": "already owned or ordered"})
            continue
        if c.get("sector") and c["sector"] in used_sectors:
            skipped.append({"symbol": sym, "label": c["label"], "reason": f"already have {c['sector']}"})
            continue
        rv = review.get(sym)
        if rv and rv["decision"] == "skip":
            skipped.append({"symbol": sym, "label": c["label"], "reason": f"Claude's review: skip. {rv.get('headline', '')}"})
            continue
        plan = dict(c["plan"], **(rv["plan"] if rv and rv.get("plan_source") == "ai" else {}))
        if not rv:
            rv, plan, why = rule_check(c, plan)
            if why:
                skipped.append({"symbol": sym, "label": c["label"], "reason": why})
                continue
        z = suggest(sim, {"symbol": sym, "entry": plan.get("entry_high"), "stop": plan.get("stop"),
                          "conviction": (rv or {}).get("conviction") or c.get("conviction"), "top_pick": c.get("top_pick"),
                          "earnings": c.get("earnings"), "horizon_days": _hz(c.get("horizon")),
                          "sector": c.get("sector"), "reviewed": True}, regime, sectors)
        if not z["shares"]:
            skipped.append({"symbol": sym, "label": c["label"], "reason": z.get("why_zero") or "doesn't fit"})
            continue
        if z["dollars"] < eq * config.MIN_POSITION_PCT / 100:
            skipped.append({"symbol": sym, "label": c["label"],
                            "reason": f"only room for {z['shares']} share(s) ≈ {_money(z['dollars'])}, "
                                      f"under the {config.MIN_POSITION_PCT:g}% minimum"})
            continue
        items.append({"symbol": sym, "name": c.get("name"), "label": c["label"], "shares": z["shares"],
                      "dollars": z["dollars"], "risk": z["risk_dollars"], "pct_equity": z["pct_equity"],
                      "entry": plan.get("entry_high"), "entry_low": plan.get("entry_low"), "stop": plan.get("stop"),
                      "target": plan.get("target"), "sector": c.get("sector"), "conviction": c.get("conviction"),
                      "limits": z["limits"], "review": rv})
        # what this purchase uses up before sizing the next one
        sim["cash"] -= z["dollars"]
        sim["open_risk"] += z["risk_dollars"]
        sim["positions"] = sim["positions"] + [{"symbol": sym, "qty": z["shares"], "price": plan["entry_high"],
                                                "avg": plan["entry_high"], "stop": {"price": plan["stop"]}}]
        sectors[sym] = c.get("sector")
        if c.get("sector"):
            used_sectors.add(c["sector"])
        if sim["cash"] - sim["pending_cost"] - eq * config.CASH_RESERVE_PCT / 100 < 1 or \
                eq * config.MAX_TOTAL_RISK_PCT / 100 - sim["open_risk"] < 0.5:
            break
    leftover = sim["cash"] - sim["pending_cost"] - eq * config.CASH_RESERVE_PCT / 100
    return {"review_at": rv_all.get("at") if has_rv else None, "review_summary": rv_all.get("summary") if has_rv else None,
            "review_sources": rv_all.get("sources") if has_rv else None,
            "free_cash": round(max(free0, 0), 2), "risk_room": round(max(room0, 0), 2), "items": items,
            "skipped": skipped, "leftover_cash": round(max(leftover, 0), 2),
            "risk_after": round(sim["open_risk"], 2), "equity": eq,
            "reserve": round(eq * config.CASH_RESERVE_PCT / 100, 2)}



def _fill_plan(order, held, used_sectors, review, snap, eq, free0, room0, rv_all):
    has_rv = bool(rv_all.get("at")) and rv_all.get("date") in (None, _today_et())
    """Fill the total risk budget in rank order: each stock gets as many shares as fit under the
    per-stock risk limit (halved if earnings fall inside its holding window), the one-stock limit,
    the remaining total risk room and the free cash. Then the next stock."""
    base = eq * config.RISK_PER_TRADE_PCT / 100
    cash_left, risk_left = free0, room0
    items, skipped = [], []
    today = dt.date.today()
    for c in order:
        sym = c["symbol"]
        rv = review.get(sym)
        if sym in held:
            skipped.append({"symbol": sym, "label": c["label"], "reason": "already owned or ordered"})
            continue
        if c.get("sector") and c["sector"] in used_sectors:
            skipped.append({"symbol": sym, "label": c["label"], "reason": f"already have {c['sector']}"})
            continue
        if rv and rv["decision"] == "skip":
            skipped.append({"symbol": sym, "label": c["label"], "reason": f"Claude's review: skip. {rv.get('headline', '')}"})
            continue
        plan = dict(c["plan"], **(rv["plan"] if rv and rv.get("plan_source") == "ai" else {}))
        if not rv:
            rv, plan, why = rule_check(c, plan)
            if why:
                skipped.append({"symbol": sym, "label": c["label"], "reason": why})
                continue
        entry, stop = plan.get("entry_high"), plan.get("stop")
        if not entry or not stop or stop >= entry:
            skipped.append({"symbol": sym, "label": c["label"], "reason": "no usable buy price/stop"})
            continue
        conv = (rv or {}).get("conviction") or c.get("conviction")
        if conv == 1:
            skipped.append({"symbol": sym, "label": c["label"], "reason": "conviction too low to buy"})
            continue
        cap, notes = base, []
        if c.get("earnings"):
            try:
                days = (dt.date.fromisoformat(c["earnings"][:10]) - today).days
                if 0 <= days <= _hz(c.get("horizon")):
                    cap *= 0.5
                    notes.append(f"earnings in {days} days: half size")
            except ValueError:
                pass
        per = entry - stop
        if per > cap:
            skipped.append({"symbol": sym, "label": c["label"],
                            "reason": f"1 share risks {_money(per)} ({per / eq * 100:.1f}% of the account), "
                                      f"over the {_money(cap)} per-stock limit"})
            continue
        n = min(math.floor(cap / per + 1e-9), math.floor(eq * config.MAX_POSITION_PCT / 100 / entry + 1e-9),
                math.floor(max(risk_left, 0) / per + 1e-9), math.floor(max(cash_left, 0) / entry + 1e-9))
        if n < 1:
            why = ("no risk room left" if per > risk_left else "not enough cash left" if entry > cash_left
                   else f"over the {config.MAX_POSITION_PCT:g}% one-stock limit")
            skipped.append({"symbol": sym, "label": c["label"], "reason": why})
            continue
        if n * entry < eq * config.MIN_POSITION_PCT / 100:
            skipped.append({"symbol": sym, "label": c["label"],
                            "reason": f"only room for {n} share(s) ≈ {_money(n * entry)}, under the "
                                      f"{config.MIN_POSITION_PCT:g}% minimum"})
            continue
        limits = []
        if n * per < cap - per + 1e-9:
            limits.append("risk room" if math.floor(max(risk_left, 0) / per + 1e-9) == n else
                          "cash" if math.floor(max(cash_left, 0) / entry + 1e-9) == n else
                          f"{config.MAX_POSITION_PCT:g}% one-stock limit")
        items.append({"symbol": sym, "name": c.get("name"), "label": c["label"], "shares": n,
                      "dollars": round(n * entry, 2), "risk": round(n * per, 2), "pct_equity": n * entry / eq,
                      "entry": entry, "entry_low": plan.get("entry_low"), "stop": stop, "target": plan.get("target"),
                      "sector": c.get("sector"), "conviction": conv, "limits": limits, "review": rv,
                      "steps": [f"up to {_money(cap)} risk per stock"] + notes})
        cash_left -= n * entry
        risk_left -= n * per
        if c.get("sector"):
            used_sectors.add(c["sector"])
        if cash_left < 1 or risk_left < 0.5:
            break
    return {"review_at": rv_all.get("at") if has_rv else None, "review_summary": rv_all.get("summary") if has_rv else None,
            "review_sources": rv_all.get("sources") if has_rv else None, "mode": "fill",
            "free_cash": round(max(free0, 0), 2), "risk_room": round(max(room0, 0), 2), "items": items,
            "skipped": skipped, "leftover_cash": round(max(cash_left, 0), 2),
            "risk_after": round(snap["open_risk"] + (room0 - risk_left), 2), "equity": eq,
            "reserve": round(eq * config.CASH_RESERVE_PCT / 100, 2)}
