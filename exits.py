"""Exit manager: adjusts stops/targets on positions you hold.

Rules (every scan while the market is open), using R = buy price - original stop:
  1. Up 1R            -> stop to breakeven (your buy price); OFF by default (BREAKEVEN_MODE)
  2. Up 1.5R          -> trail the stop 2.5 x ATR below the highest price since buying
  3. Earnings next day and in profit -> tighten the stop to max(buy price, price - 1 ATR)
  4. Within 2% of target with a strong trend -> lift the target by 1R (let winners run)
  5. Little progress late in the planned horizon -> flag as "dead money" (the AI review decides)

Daily AI review (Claude) may tighten the stop, change the target, or sell. Hard limits for
everything here: never buy, never lower a stop, a stop always stays below the price.
"""
import datetime as dt
import json
import logging
import os
import re
import threading

from . import clients, config, trading
from .clients import BrokerError

log = logging.getLogger("exits")
_lock = threading.Lock()


def _path():
    return os.path.join(config.DATA_DIR, "positions.json")


def load():
    try:
        with open(_path()) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save(d):
    tmp = _path() + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(d, fh, default=str)
    os.replace(tmp, _path())


def remember_plan(symbol, context):
    """Called when you buy through the site: keep the plan/thesis for later reviews."""
    with _lock:
        d = load()
        rec = d.setdefault(symbol, {})
        rec["plan_at_buy"] = {k: context.get(k) for k in ("plan", "thesis", "horizon", "earnings", "source")}
        rec.setdefault("auto", True)
        save(d)


def set_auto(symbol, on):
    with _lock:
        d = load()
        d.setdefault(symbol, {})["auto"] = bool(on)
        save(d)
    trading.log_event("auto_manage", symbol, {"on": bool(on)}, result="on" if on else "off")
    return {"ok": True}


def horizon_days(text):
    """'3-8 weeks' -> 56, '2-5 weeks' -> 35, '10 days' -> 10, '1-2 months' -> 60; default 42.
    Only numbers attached to a time unit count, so a date in the text ('exit before 2027-02-11
    earnings') is ignored."""
    if not text:
        return 42
    m = re.search(r"(\d{1,3})(?:\s*(?:-|–|to)\s*(\d{1,3}))?\s*(day|week|month)", text.lower())
    if not m:
        return 42
    hi = int(m.group(2) or m.group(1))
    unit = m.group(3)
    if unit == "month":
        return hi * 30
    if unit == "week":
        return hi * 7
    return max(hi, 3)
    nums = [int(x) for x in re.findall(r"\d+", text)]
    hi = max(nums) if nums else 6
    t = text.lower()
    if "month" in t:
        return hi * 30
    if "week" in t:
        return hi * 7
    if "day" in t:
        return max(hi, 3)
    return 42


def _cushion(price):
    return max(0.0025 * price, 0.01)


def plan_changes(sym, pos, rec, f, earnings_date, today=None):
    """Pure function: what the rules want. Returns dict(stop, target, reasons, flags)."""
    today = today or dt.date.today()
    entry, price = pos["avg"], pos["price"]
    stop = (pos.get("stop") or {}).get("price")
    target = (pos.get("target") or {}).get("price")
    R = rec.get("R") or 0
    atr = f.get("atr") if f else None
    hi = max(rec.get("high", price), price)
    new_stop, new_target, reasons, flags = stop, target, [], []
    if R <= 0:
        return {"stop": stop, "target": target, "reasons": [], "flags": ["no original stop, so R unknown"]}
    gain_R = (price - entry) / R

    if stop is not None:
        cand, why = stop, []
        be_gain = gain_R
        if config.BREAKEVEN_MODE == "close":
            pc = f.get("prev_close") if f else None
            be_gain = (pc - entry) / R if pc else -1
        if config.BREAKEVEN_MODE in ("close", "intraday") and be_gain >= 1 and entry > cand:
            cand = entry
            why.append(f"up {gain_R:.1f}R: stop to breakeven")
        if gain_R >= 1.5 and atr:
            trail = hi - 2.5 * atr
            if trail > cand:
                cand = trail
                why.append(f"up {gain_R:.1f}R: trailing 2.5×ATR below the high of ${hi:.2f}")
        if earnings_date and price > entry and atr:
            try:
                days = (dt.date.fromisoformat(earnings_date[:10]) - today).days
                if 0 <= days <= (3 if today.weekday() == 4 else 1):
                    guard = max(entry, price - atr)
                    if guard > cand:
                        cand = guard
                        why.append(f"earnings {earnings_date}: tightened to protect the gain")
            except ValueError:
                pass
        cand = min(cand, price - 2 * _cushion(price))     # always stays below the price
        if cand > stop + _cushion(price):                  # ignore tiny moves (no churn)
            new_stop = cand
            reasons += why

    if target and f and price >= target * 0.98:
        strong = (f.get("sma20") and f.get("sma50") and price > f["sma20"] > f["sma50"]
                  and (f.get("rsi") or 50) < 80)
        if strong:
            new_target = target + R
            reasons.append(f"near target with a strong trend: target lifted 1R to ${new_target:.2f}")

    held_days = (today - dt.date.fromisoformat(rec.get("first_seen", today.isoformat()))).days
    hz = horizon_days(((rec.get("plan_at_buy") or {}).get("horizon")))
    if held_days >= 0.75 * hz and gain_R < 0.5:
        flags.append(f"dead money: {held_days} days held, only {gain_R:+.1f}R")
    return {"stop": new_stop and trading.px(new_stop), "target": new_target and trading.px(new_target),
            "reasons": reasons, "flags": flags, "gain_R": gain_R}


def track(positions):
    """Create/refresh tracking records (R, high since entry) for current positions."""
    with _lock:
        d = load()
        today = dt.date.today().isoformat()
        for p in positions:
            rec = d.setdefault(p["symbol"], {})
            rec.setdefault("auto", True)
            if rec.get("entry") != p["avg"] or not rec.get("first_seen"):
                # new position (or added to): R comes from the stop in place now
                rec["entry"] = p["avg"]
                rec["first_seen"] = rec.get("first_seen") or today
                st = (p.get("stop") or {}).get("price")
                rec["initial_stop"] = st
                rec["R"] = (p["avg"] - st) if st and st < p["avg"] else None
                rec["high"] = max(p["price"], p["avg"])
            rec["high"] = max(rec.get("high") or 0, p["price"], p.get("day_high") or 0)
        held = {p["symbol"] for p in positions}
        closed = [dict(d[s], symbol=s) for s in d if s not in held and d[s].get("first_seen")]
        for c in closed:
            d.pop(c["symbol"])  # position closed: forget its tracking (keeps plans for pending buys)
        if closed:              # ...but keep R and the plan for the scorecard
            path = os.path.join(config.DATA_DIR, "closed_positions.json")
            try:
                with open(path) as fh:
                    arch = json.load(fh)
            except (OSError, ValueError):
                arch = []
            arch = (arch + [{k: c.get(k) for k in ("symbol", "first_seen", "entry", "R", "initial_stop", "plan_at_buy")}
                            for c in closed])[-500:]
            with open(path + ".tmp", "w") as fh:
                json.dump(arch, fh, default=str)
            os.replace(path + ".tmp", path)
        save(d)
        return d


def run_rules(broker, features_for, earnings):
    """One pass of the rules over all auto-managed positions."""
    pf = trading.portfolio(broker)
    recs = track(pf["positions"])
    actions, details = [], []
    for p in pf["positions"]:
        sym = p["symbol"]
        rec = recs.get(sym, {})
        if not rec.get("auto", True) or p["qty"] < 1:
            continue
        f = features_for(sym)
        ch = plan_changes(sym, p, rec, f, earnings.get(sym))
        with _lock:
            d = load()
            if sym in d:
                d[sym]["flags"] = ch["flags"]
                d[sym]["gain_R"] = ch.get("gain_R")
                save(d)
        old_stop = (p.get("stop") or {}).get("price")
        old_target = (p.get("target") or {}).get("price")
        if ch["stop"] == old_stop and ch["target"] == old_target:
            continue
        stop_limit = None
        if p.get("stop") and p["stop"].get("limit") and ch["stop"]:
            stop_limit = trading.px(ch["stop"] - (p["stop"]["price"] - p["stop"]["limit"]))
        try:
            trading.edit_exits(broker, sym, stop=ch["stop"], stop_limit=stop_limit, target=ch["target"])
            note = "; ".join(ch["reasons"])
            trading.log_event("auto_exit", sym, {"stop": [old_stop, ch["stop"]], "target": [old_target, ch["target"]]},
                              result=note)
            _note(sym, f"Rules: {note}")
            actions.append(sym)
            details.append({"symbol": sym, "stop": [old_stop, ch["stop"]], "target": [old_target, ch["target"]],
                            "note": note})
        except BrokerError as e:
            trading.log_event("auto_exit", sym, {"stop": ch["stop"], "target": ch["target"]}, error=str(e))
    run_rules.last_details = details
    return actions


def _num(x):
    try:
        x = float(x)
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


def _remember_review(sym, a, act, price):
    """Keep this review (and its numeric watch trigger) so tomorrow's review and the after-close
    check can use it. A new review replaces the old trigger and clears a hit."""
    below, above = _num(a.get("watch_below")), _num(a.get("watch_above"))
    by = a.get("watch_by")
    try:
        by = dt.date.fromisoformat(str(by)[:10]).isoformat() if by else None
    except ValueError:
        by = None
    if below and below >= price:
        below = None                      # would trigger immediately: not a real trigger
    watch = {"text": a.get("watch") or "", "below": below,
             "above": above if (above and by) else None, "by": by if (above and by) else None}
    with _lock:
        d = load()
        if sym not in d:
            return
        d[sym]["last_review"] = {"date": dt.date.today().isoformat(), "action": act, "price": price,
                                 "reason": a.get("reason", ""), "fundamental": a.get("fundamental", ""),
                                 "key_risk": a.get("key_risk", ""), "watch": watch}
        d[sym]["watch"] = watch
        d[sym].pop("watch_hit", None)
        save(d)


def check_watch(positions, today=None):
    """After the close: did any position hit the trigger its last review set? Marks it (once) so the
    next review must act on it. Returns [(symbol, message)] for alerts."""
    today = today or dt.date.today()
    out = []
    with _lock:
        d = load()
        for p in positions:
            rec = d.get(p["symbol"]) or {}
            w = rec.get("watch") or {}
            if rec.get("watch_hit") or not w:
                continue
            close = p["price"]
            msg = None
            if w.get("below") and close < w["below"]:
                msg = f"closed at ${close:.2f}, below the ${w['below']:.2f} early-exit level"
            elif w.get("above") and w.get("by") and today.isoformat() >= w["by"] and close < w["above"]:
                msg = f"still ${close:.2f} on {w['by']}, short of the ${w['above']:.2f} it needed (dead money)"
            if msg:
                rec["watch_hit"] = {"date": today.isoformat(), "what": msg, "trigger": w.get("text")}
                rec["last_note"] = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                                    "text": f"Watch trigger hit: {msg}. The next AI review must act on it."}
                out.append((p["symbol"], msg))
        if out:
            save(d)
    return out


def _note(sym, text):
    with _lock:
        d = load()
        if sym in d:
            d[sym]["last_note"] = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "text": text}
            save(d)


# ------------------------------------------------------------------ AI review
SYSTEM = """You manage the exits on one individual investor's stock positions (they hold for days to \
months). For each position you get the buy price, current price, stop and target, the gain in R \
(R = buy price minus original stop), days held, the plan and thesis at purchase if known, trend \
numbers, upcoming earnings and the last week of headlines.

For each position choose ONE action:
- "hold": exits are fine as they are
- "tighten_stop": raise the stop (give new_stop; it must be above the current stop and below the price)
- "change_target": move the take-profit (give new_target, above the current price)
- "tighten_and_target": both of the above
- "exit": sell now at market (only with a clear reason: thesis broken, serious negative news, \
earnings risk you judge not worth holding through, or dead money with better uses of capital)

You may NOT lower a stop. Be decisive but not jumpy: normal pullbacks inside an intact uptrend \
are not a reason to exit. Use only the data given; do not invent news.

Judging positions, especially ones that are down:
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
- Market regime is given: in a "downtrend" market, tighten stops on winners more readily.
- Holdings come with deeper research (earnings surprises, insider buys/sells, recent SEC filings, \
sector-ETF strength, analyst ratings, recent headlines). Use it.
- Insider SELLING is weak evidence on its own: steady selling by executives of a fast-growing stock \
after a big run is usually routine (planned sales, option exercises, taxes). Treat it as a real risk \
only when it is unusual: several top executives selling large stakes at once, a sudden change from \
their normal pattern, or selling right after an upbeat announcement. Insider BUYING is the stronger \
signal. Do not make routine selling the key risk when something more specific to the stock exists.

Write like an experienced trader briefing the investor. For every position give:
- reason: 1-2 sentences on the decision, with specific numbers (prices, % moves, distance to stop/target).
- fundamental: one line on the latest earnings result or guidance and what it means for this trade \
(from research or the thesis at buy); write "not in the data" if it is missing, never guess.
- watch: ONE concrete early-exit trigger short of the stop, with a price or a time limit \
(e.g. "a close below $46.50, the 20-day average, on heavy volume" or "no new high by Dec 24: dead money"). \
A price trigger must sit meaningfully above the stop (at least half an ATR above it); if the only \
sensible level is that close to the stop, use a time limit instead. For a position held 10+ trading \
days that has gone nowhere, prefer a time limit (dead money ties up cash the account could use).
- key_risk: the single biggest risk to this position right now, specific to it (e.g. high beta in a \
weak market, guidance warning, insider selling, a thin target, a big recent run-up).
Label anything that is an inference rather than a fact in the data with "(unverified)". Look at the positions TOGETHER before writing: if several are the same bet (same sector or theme, \
or all momentum stocks after big runs in a weak market, so one market pullback would hit them all), \
say so in key_risk for each affected position, in one short clause.

Also give the watch trigger as numbers so the system can check it after each close: \
watch_below = a closing price that would trigger it (or null), and/or watch_above + watch_by = a \
price the stock must close above by a date (YYYY-MM-DD) or it is dead money (or nulls).

Memory: "previous_review" is what you said last time (decision, reasons, watch trigger, key risk). \
Start each reason by saying what changed since then, or "No change since <date>". If \
"watch_triggered" is set, your own trigger was hit: either exit, or explain specifically why the \
situation is different from what you expected, and set a new trigger.

Inside text values never use double quotes (use single quotes) so the JSON stays valid.
Return ONLY JSON: {"positions": [{"symbol": "...", "action": "...", "new_stop": null, \
"new_target": null, "reason": "...", "fundamental": "...", "watch": "...", "key_risk": "...", \
"watch_below": null, "watch_above": null, "watch_by": null}]}"""


def _stop_floor(ns, price, atr):
    """Claude's tightened stop may not sit closer than MIN_STOP_ATR average daily ranges below the
    price (the same floor new plans get), so ordinary swings don't knock the position out."""
    if not atr or price - ns >= config.MIN_STOP_ATR * atr:
        return ns, ""
    floor = trading.px(price - config.MIN_STOP_ATR * atr)
    return floor, (f"(Rule: stop lowered from ${ns:.2f} to ${floor:.2f}, {config.MIN_STOP_ATR:g}x the "
                   f"${atr:.2f} average daily range below the price.)")


def _market_days(since_iso, today):
    try:
        d = dt.date.fromisoformat(str(since_iso)[:10])
    except (TypeError, ValueError):
        return 99
    n = 0
    while d < today:
        d += dt.timedelta(days=1)
        n += d.weekday() < 5
    return n


def review_trigger(p, rec, f, earnings_date, today=None, lean=False):
    """Why this holding needs Claude's review today, or None. Stops, targets and watch levels are
    checked every 15 minutes without AI, so Claude is only paid to look when something changed.
    lean (over the monthly AI budget): only the urgent reasons."""
    today = today or dt.date.today()
    last = rec.get("last_review") or {}
    price, atr = p["price"], (f or {}).get("atr")
    stop = (p.get("stop") or {}).get("price")
    watch = (rec.get("watch") or {}).get("below")
    if not last:
        return "first review"
    if rec.get("watch_hit"):
        return "its watch level was hit"
    if atr:
        moved = abs(price - (last.get("price") or price)) / atr
        if moved >= (2 if lean else config.POSITION_REVIEW_MOVE_ATR):
            return f"moved {moved:.1f} average daily ranges since the last review"
        if stop and price - stop <= atr:
            return "within one daily range of its stop"
        if watch and price - watch <= 0.5 * atr:
            return "close to its watch level"
    if earnings_date:
        try:
            days = (dt.date.fromisoformat(str(earnings_date.get("date") if isinstance(earnings_date, dict)
                                              else earnings_date)[:10]) - today).days
            if 0 <= days <= 7:
                return f"earnings in {days} days"
        except (TypeError, ValueError):
            pass
    if lean:
        return None
    gain_r = ((price - p["avg"]) / rec["R"]) if rec.get("R") else None
    if gain_r is not None and gain_r >= 1.5 and last.get("action") == "hold":
        return "past +1.5R with no profit protection yet"
    if _market_days(last.get("date"), today) >= config.POSITION_REVIEW_EVERY_DAYS:
        return f"not reviewed for {config.POSITION_REVIEW_EVERY_DAYS}+ market days"
    return None


def ai_review(broker, features_for, earnings, finnhub, runner=None, research_fn=None, regime=None,
              force=False, lean=False):
    runner = runner or clients.claude
    pf = trading.portfolio(broker)
    recs = track(pf["positions"])
    items, skipped = [], {}
    for p in pf["positions"]:
        sym = p["symbol"]
        rec = recs.get(sym, {})
        if not rec.get("auto", True) or p["qty"] < 1:
            continue
        f = features_for(sym) or {}
        if not force:
            why = review_trigger(p, rec, f, earnings.get(sym), lean=lean)
            if not why:
                skipped[sym] = "no change worth a review"
                continue
        R = rec.get("R")
        try:
            news = [n.get("headline") for n in (finnhub.company_news(sym) or [])[:6]]
        except Exception:
            news = []
        items.append({
            "symbol": sym, "shares": p["qty"], "buy_price": p["avg"], "price": p["price"],
            "pl_pct": round(p["pl_pct"] * 100, 2), "gain_R": round((p["price"] - p["avg"]) / R, 2) if R else None,
            "stop": (p.get("stop") or {}).get("price"), "target": (p.get("target") or {}).get("price"),
            "days_held": (dt.date.today() - dt.date.fromisoformat(rec.get("first_seen", dt.date.today().isoformat()))).days,
            "plan_at_buy": rec.get("plan_at_buy"), "flags": rec.get("flags"),
            "next_earnings": earnings.get(sym),
            "trend": {k: (round(f[k], 3) if isinstance(f.get(k), float) else f.get(k))
                      for k in ("r1w", "r1m", "r3m", "sma20", "sma50", "sma200", "rsi", "atr", "off_high")},
            "news_7d": news,
            "previous_review": rec.get("last_review"), "watch_triggered": rec.get("watch_hit")})
    if not items:
        return {"reviewed": 0, "actions": [], "skipped": skipped}
    if research_fn:
        res = research_fn([p for p in pf["positions"] if p["symbol"] in {i["symbol"] for i in items}])
        for i in items:
            i["research"] = res.get(i["symbol"])
    text, usage = runner(SYSTEM, "Positions:\n" + json.dumps({"account_mode": pf["mode"], "market_regime": regime,
                                                               "positions": items}, default=str),
                         max_tokens=6000, model=config.POSITION_REVIEW_MODEL)
    data = clients.parse_json(text, runner=runner, model=config.LIGHT_REVIEW_MODEL, require="positions")
    by = {p["symbol"]: p for p in pf["positions"]}
    done, notes = [], []
    for a in data.get("positions", []):
        sym = str(a.get("symbol", "")).upper()
        if sym not in by or sym not in {i["symbol"] for i in items}:
            continue
        p = by[sym]
        act, reason = a.get("action", "hold"), a.get("reason", "")
        extra = [f"{lbl}: {str(a.get(k)).strip().rstrip('.')}." for k, lbl in
                 (("fundamental", "Fundamentals"), ("watch", "Watch"), ("key_risk", "Key risk")) if a.get(k)]
        if extra:
            reason = (reason.strip() + " " + " ".join(extra)).strip()
        _remember_review(sym, a, act, p["price"])
        cur_stop = (p.get("stop") or {}).get("price")
        cur_target = (p.get("target") or {}).get("price")
        try:
            if act == "exit":
                trading.sell_now(broker, sym)
                trading.log_event("ai_exit", sym, {"price": p["price"]}, result=reason)
                done.append((sym, "sold"))
                notes.append({"symbol": sym, "action": "sold", "reason": reason, "price": p["price"],
                              "qty": p["qty"], "pl": p["pl"]})
                continue
            new_stop, new_target = cur_stop, cur_target
            if act in ("tighten_stop", "tighten_and_target") and a.get("new_stop"):
                ns = float(a["new_stop"])
                ns, floor_note = _stop_floor(ns, p["price"], (features_for(sym) or {}).get("atr"))
                if floor_note:
                    reason += " " + floor_note
                if (cur_stop is None or ns > cur_stop) and ns < p["price"] - _cushion(p["price"]):
                    new_stop = ns
                else:
                    reason += " (stop change rejected by guardrail)"
            if act in ("change_target", "tighten_and_target") and a.get("new_target"):
                nt = float(a["new_target"])
                if nt > p["price"] * 1.005:
                    new_target = nt
                else:
                    reason += " (target change rejected by guardrail)"
            if (new_stop, new_target) != (cur_stop, cur_target):
                sl = None
                if p.get("stop") and p["stop"].get("limit") and new_stop:
                    sl = trading.px(new_stop - (p["stop"]["price"] - p["stop"]["limit"]))
                trading.edit_exits(broker, sym, stop=new_stop, stop_limit=sl, target=new_target)
                trading.log_event("ai_exit", sym, {"stop": [cur_stop, new_stop], "target": [cur_target, new_target]},
                                  result=reason)
                done.append((sym, act))
                notes.append({"symbol": sym, "action": act, "reason": reason, "stop": [cur_stop, new_stop],
                              "target": [cur_target, new_target]})
        except BrokerError as e:
            trading.log_event("ai_exit", sym, {"action": act}, error=str(e))
            reason += f" (failed: {e})"
        _note(sym, f"AI review ({act}): {reason}")
    return {"reviewed": len(items), "actions": done, "notes": notes, "usage": usage, "skipped": skipped}
