"""Background engine: keeps data fresh, re-ranks every SCAN_MINUTES during market hours,
and asks Claude for write-ups every AI_REFRESH_MINUTES. Everything it shows lives in
self.state, which the web server reads."""
import copy
import datetime as dt
import json
import logging
import os
import pickle
import threading
import time
import traceback
from zoneinfo import ZoneInfo

import numpy as np

from . import ai, alerts, config, costs, exits, scorecard, scoring, sizing, swaps, toppick, tracker, trading
from .clients import SEC, Alpaca, Finnhub

log = logging.getLogger("engine")
ET = ZoneInfo("America/New_York")
UTC = dt.timezone.utc


def now_utc():
    return dt.datetime.now(UTC)


def iso(t):
    return t.isoformat() if t else None


def parse_ts(s):
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))



def stale_market_note(state, level):
    """True when the AI's one-line market note was written for a different market condition than now
    (e.g. it says "uptrend" after the S&P 500 entered a downtrend). Such a note is hidden from the
    page and from later AI prompts until the next write-up."""
    note = state.get("market_note") or ""
    if not note or not level:
        return False
    written_for = state.get("market_note_regime")
    if written_for:
        return written_for != level
    return level not in note.lower()          # notes from before the condition was recorded

class Engine:
    def __init__(self, alpaca=None, finnhub=None, ai_runner=None, sec=None, claude_runner=None):
        self.alpaca = alpaca or Alpaca()
        self.finnhub = finnhub or Finnhub()
        self.sec = sec or SEC()
        self.ai_runner = ai_runner or ai.run
        self.claude_runner = claude_runner  # None -> real API
        self.lock = threading.Lock()
        self.force_ai = False
        self.force_top_pick = False
        self.etf_feat = {}
        self.feat_cache = {}
        self.scored_rows = []
        self.force_review = False
        self.force_swaps_manual = False
        self.force_swaps = False
        os.makedirs(config.DATA_DIR, exist_ok=True)

        self.universe = self._load_json("universe.json", {})      # sym -> {name, exchange, type}
        self.profiles = self._load_json("profiles.json", {})      # sym -> {mcap, sector, name, at}
        self.meta = self._load_json("meta.json", {})
        self.enrich_cache = {}
        self.earnings = {}                                         # sym -> next date
        self.earnings_at = None
        self.history = self._load_pickle("history.pkl", {})       # sym -> dict of arrays
        self.shortlist = []
        self.spy_feat = None
        self.clock = {}
        self.state = self._load_json("state.json", None) or {
            "status": {}, "picks": [], "picks_source": None, "market_note": "",
            "quant": [], "spy": None}
        self.state.setdefault("status", {})["errors"] = []
        # nothing is running at startup; clear "busy" flags that may have been saved mid-run
        for k in ("ai_running", "top_pick_running", "review_running", "swaps_running", "history_progress",
                  "ai_queued", "top_pick_queued", "review_queued", "swaps_queued"):
            self.state["status"].pop(k, None)

    # ------------------------------------------------------------ persistence
    def _path(self, name):
        return os.path.join(config.DATA_DIR, name)

    def _load_json(self, name, default):
        try:
            with open(self._path(name)) as fh:
                return json.load(fh)
        except Exception:
            return default

    def _save_json(self, name, obj):
        tmp = self._path(name + ".tmp")
        with open(tmp, "w") as fh:
            json.dump(obj, fh, default=str)
        os.replace(tmp, self._path(name))

    def _load_pickle(self, name, default):
        try:
            with open(self._path(name), "rb") as fh:
                return pickle.load(fh)
        except Exception:
            return default

    def _save_pickle(self, name, obj):
        tmp = self._path(name + ".tmp")
        with open(tmp, "wb") as fh:
            pickle.dump(obj, fh)
        os.replace(tmp, self._path(name))

    def get_state(self):
        with self.lock:
            return copy.deepcopy(self.state)

    def _publish(self, **updates):
        with self.lock:
            self.state.update(updates)
            self._save_json("state.json", self.state)

    def _status(self, **updates):
        with self.lock:
            self.state["status"].update(updates)

    def _error(self, where, e):
        log.error("%s: %s\n%s", where, e, traceback.format_exc())
        with self.lock:
            errs = self.state["status"].setdefault("errors", [])
            errs.append({"at": iso(now_utc()), "where": where, "msg": str(e)[:300]})
            del errs[:-5]
        # a brief outage of Alpaca or another service while the market is closed (weekend maintenance is
        # common) puts nothing at risk; show it on the page but don't send hourly phone alerts about it
        if "failed after" in str(e) and not (self.clock or {}).get("is_open"):
            return
        alerts.error(where, str(e))

    # ------------------------------------------------------------ data refresh
    def build_universe(self):
        log.info("building universe")
        assets = self.alpaca.assets()
        al = {a["symbol"]: a for a in assets
              if a.get("tradable") and a.get("exchange") in config.ALLOWED_EXCHANGES}
        fh = self.finnhub.symbols()
        if fh:
            types = {s["symbol"]: s.get("type") for s in fh}
            uni = {s: {"name": a.get("name"), "exchange": a["exchange"], "type": types.get(s)}
                   for s, a in al.items() if types.get(s) in config.ALLOWED_TYPES}
        else:  # Finnhub unavailable: fall back to name heuristics
            bad = (" ETF", " ETN", " FUND", " TRUST", "WARRANT", " UNIT", " RIGHT", "ISHARES",
                   "SPDR", "PROSHARES", "DIREXION", "INVESCO", "VANGUARD", "ACQUISITION")
            uni = {s: {"name": a.get("name"), "exchange": a["exchange"], "type": "?"}
                   for s, a in al.items()
                   if not any(b in (a.get("name") or "").upper() for b in bad)
                   and "/" not in s}
        self.universe = uni
        self.meta["universe_at"] = iso(now_utc())
        self._save_json("universe.json", uni)
        self._save_json("meta.json", self.meta)
        log.info("universe: %d symbols", len(uni))

    def refresh_history(self, market_open):
        syms = sorted(set(self.universe) | {"SPY"} | set(toppick.SECTOR_ETFS))
        end = now_utc() - dt.timedelta(minutes=16)
        if market_open:  # completed sessions only; today's bar comes from snapshots
            end = dt.datetime.combine(dt.datetime.now(ET).date(), dt.time(0, 0), ET).astimezone(UTC)
        start = end - dt.timedelta(days=400)
        log.info("refreshing daily history for %d symbols", len(syms))
        hist = {}
        for i in range(0, len(syms), 100):
            batch = syms[i:i + 100]
            bars = self.alpaca.daily_bars(batch, start, end)
            for s, b in bars.items():
                if len(b) < 130:
                    continue
                hist[s] = {"c": np.array([x["c"] for x in b], float),
                           "h": np.array([x["h"] for x in b], float),
                           "l": np.array([x["l"] for x in b], float),
                           "v": np.array([x["v"] for x in b], float),
                           "last_date": b[-1]["t"][:10]}
            self._status(history_progress=f"{min(i + 100, len(syms))}/{len(syms)}")
        self.history = hist
        self.meta["history_at"] = iso(now_utc())
        self._save_pickle("history.pkl", hist)
        self._save_json("meta.json", self.meta)
        self._status(history_progress=None)
        log.info("history: %d symbols with enough data", len(hist))

    def liquid_symbols(self):
        out = []
        for s, h in self.history.items():
            if s not in self.universe:
                continue
            c, v = h["c"], h["v"]
            if c[-1] >= config.MIN_PRICE and np.mean(c[-20:] * v[-20:]) >= config.MIN_DOLLAR_VOLUME:
                out.append(s)
        return out

    def fetch_profiles(self, budget_seconds=45):
        need = [s for s in self.liquid_symbols()
                if s not in self.profiles or
                (now_utc() - parse_ts(self.profiles[s]["at"])).days > 14]
        self._status(profiles_pending=len(need))
        if not need or not config.FINNHUB_API_KEY:
            return
        t0, done = time.time(), 0
        for s in need:
            if time.time() - t0 > budget_seconds:
                break
            p = self.finnhub.profile(s) or {}
            self.profiles[s] = {"mcap": p.get("marketCapitalization"),
                                "sector": p.get("finnhubIndustry") or None,
                                "name": p.get("name"), "at": iso(now_utc())}
            done += 1
        self._save_json("profiles.json", self.profiles)
        self._status(profiles_pending=len(need) - done)

    def refresh_earnings(self):
        cal = self.finnhub.earnings_calendar(30)
        e = {}
        for x in sorted(cal, key=lambda x: x.get("date") or ""):
            s = x.get("symbol")
            if s and s not in e:
                e[s] = x.get("date") + (" (%s)" % x["hour"].upper() if x.get("hour") else "")
        # holdings and waiting orders matter most, and their next report is often more than 30 days
        # out: look each one up further ahead, and estimate it from the last report if still unknown
        for s in self._earnings_watch():
            if s in e:
                continue
            try:
                d = self._earnings_for(s)
                if d:
                    e[s] = d
            except Exception as ex:
                log.info("earnings lookup %s: %s", s, ex)
        self.earnings = e
        self.earnings_at = now_utc()

    def _earnings_watch(self):
        if not (config.TRADING_ENABLED and config.ALPACA_KEY_ID):
            return []
        try:
            pf = trading.portfolio(self.alpaca)
            return sorted({p["symbol"] for p in pf["positions"]} | {o["symbol"] for o in pf.get("pending") or []})
        except Exception:
            return []

    def _earnings_for(self, sym):
        """Next earnings date for one stock: Finnhub up to 120 days out; otherwise an estimate of one
        quarter (91 days) after the last earnings release (SEC 8-K item 2.02)."""
        cal = self.finnhub.earnings_calendar(120, symbol=sym) or []
        dates = sorted(x.get("date") for x in cal if x.get("date") and (x.get("symbol") or sym) == sym)
        if dates:
            x = next(c for c in cal if c.get("date") == dates[0])
            return dates[0] + (" (%s)" % x["hour"].upper() if x.get("hour") else "")
        f8 = [f for f in (self.sec.recent_filings(sym, days=130, forms=("8-K",)) or [])
              if "2.02" in str(f.get("items") or "")]
        if f8:
            last = dt.date.fromisoformat(f8[0]["date"][:10])
            est = last + dt.timedelta(days=91)
            while est <= dt.date.today():
                est += dt.timedelta(days=91)
            return f"{est.isoformat()} (estimated: about one quarter after the {last.isoformat()} report; not confirmed)"
        return None

    def earnings_soon(self, days=7):
        today = dt.date.today()
        out = set()
        for s, d in self.earnings.items():
            try:
                if 0 <= (dt.date.fromisoformat(d[:10]) - today).days <= days:
                    out.add(s)
            except ValueError:
                pass
        return out

    # ------------------------------------------------------------ scan
    def session_fraction(self):
        if not self.clock.get("is_open"):
            return 1.0
        close = parse_ts(self.clock["next_close"])
        open_ = close - dt.timedelta(hours=6, minutes=30)
        elapsed = (now_utc() - dt.timedelta(minutes=15) - open_).total_seconds() / 60
        return max(0.0, min(1.0, elapsed / 390))

    def _snap(self, s):
        if not s:
            return None
        lt, db, pb = s.get("latestTrade") or {}, s.get("dailyBar") or {}, s.get("prevDailyBar") or {}
        price = lt.get("p") or db.get("c")
        # outside the session the latest trade is a thin after-hours print; the daily bar's close is the
        # official regular-session close
        if not (self.clock or {}).get("is_open") and db.get("c"):
            price = db["c"]
        if not price:
            return None
        return {"price": price, "day_volume": db.get("v"), "day_high": db.get("h"),
                "day_low": db.get("l"), "day_date": (db.get("t") or "")[:10],
                "prev_close": pb.get("c")}

    def scan(self):
        frac = self.session_fraction()
        min_cap = config.MIN_MARKET_CAP_M
        syms = [s for s in self.liquid_symbols()
                if (self.profiles.get(s) or {}).get("mcap") and self.profiles[s]["mcap"] >= min_cap]
        pick_syms = [p["symbol"] for p in self.state.get("picks", [])]
        if (self.state.get("top_pick") or {}).get("symbol"):
            pick_syms.append(self.state["top_pick"]["symbol"])
        want = sorted(set(syms) | set(pick_syms) | {"SPY"} | set(toppick.SECTOR_ETFS))
        snaps = {}
        for i in range(0, len(want), 200):
            snaps.update(self.alpaca.snapshots(want[i:i + 200]))

        def feat(s):
            h = self.history.get(s)
            if not h:
                return None
            sn = self._snap(snaps.get(s))
            if sn:
                sn["is_new_day"] = sn["day_date"] > h["last_date"] if sn["day_date"] else False
            return scoring.features(h, sn, frac, None if s == "SPY" else self.spy_feat)

        self.spy_feat = feat("SPY")
        self.etf_feat = {e: feat(e) for e in toppick.SECTOR_ETFS if e in self.history}
        spy = self.spy_feat
        rows = []
        for s in syms:
            try:
                f = feat(s)
            except Exception as e:  # one bad symbol shouldn't stop the scan
                log.debug("features %s: %s", s, e)
                continue
            if not f or f["price"] < config.MIN_PRICE or f["adv20"] < config.MIN_DOLLAR_VOLUME:
                continue
            p = self.profiles.get(s, {})
            rows.append({"symbol": s, "name": p.get("name") or self.universe.get(s, {}).get("name"),
                         "sector": p.get("sector"), "mcap": p.get("mcap"), "f": f})
        self.feat_cache = {r["symbol"]: r["f"] for r in rows}
        scoring.score(rows, self.earnings_soon())
        self.scored_rows = rows
        calm = scoring.drop_most_volatile(rows)
        for r in rows[:80] + calm[:80]:
            r["plan"] = scoring.levels(r["f"])
        self.shortlist = scoring.pick_with_sector_cap(calm, config.SHORTLIST_N)
        by_sym = {r["symbol"]: r for r in rows}

        quant = [self._row_out(r) for r in scoring.pick_with_sector_cap(calm, 40)]

        # refresh live numbers on the current picks
        picks = self.state.get("picks", [])
        for p in picks:
            f = (by_sym.get(p["symbol"]) or {}).get("f") or feat(p["symbol"])
            if f:
                p["price"], p["day_chg"] = round(f["price"], 2), f["day_chg"]
                if p["symbol"] in by_sym:
                    p["score"] = by_sym[p["symbol"]]["score"]
        tp = self.state.get("top_pick")
        if tp and tp.get("symbol"):
            f = (by_sym.get(tp["symbol"]) or {}).get("f") or feat(tp["symbol"])
            if f:
                tp["price"], tp["day_chg"] = round(f["price"], 2), f["day_chg"]
        source = self.state.get("picks_source")
        if source != "ai" or not picks:
            picks = self._quant_picks(spy)
            source = "quant"

        self.meta["last_scan"] = iso(now_utc())
        new_rg = scoring.regime(spy)
        self._regime_alert((self.state.get("regime") or {}).get("level"), (new_rg or {}).get("level"))
        extra = {}
        if stale_market_note(self.state, (new_rg or {}).get("level")):
            extra = {"market_note": "", "market_note_at": None}   # written for a market that has since changed
        self._publish(quant=quant, picks=picks, picks_source=source,
                      spy=self._spy_out(spy), universe_count=len(rows), regime=new_rg, **extra)
        self._status(last_scan=self.meta["last_scan"], snapshot_feed=self.alpaca.snapshot_feed)
        log.info("scan done: %d scored, top: %s", len(rows),
                 ", ".join(r["symbol"] for r in self.shortlist[:10]))

    def _regime_alert(self, old, new):
        """One alert when buying pauses (market enters a downtrend) or resumes."""
        if not (config.PAUSE_BUYS_IN_DOWNTREND and old and new and old != new):
            return
        if new == "downtrend":
            canceled = []
            if config.TRADING_ENABLED and config.ALPACA_KEY_ID:
                try:
                    canceled = trading.cancel_waiting_buys(self.alpaca, "market entered a downtrend")
                except Exception as e:
                    self._error("cancel buys in downtrend", e)
            note = (f" Waiting buy orders canceled: {', '.join(canceled)}." if canceled
                    else " There were no waiting buy orders to cancel.")
            alerts.send("Market downtrend: new buys paused",
                        "The S&P 500 has moved into a downtrend (below its 200-day average, with the 50-day under "
                        "the 200-day). Stock Scout will not suggest new buys until it recovers, because the backtest "
                        "showed entries in a downtrend lose money. Your positions keep their stops." + note,
                        priority="high", tags=["warning"], email=True)
        elif old == "downtrend":
            alerts.send("Market recovering: buy suggestions resume",
                        f"The S&P 500 is out of its downtrend (now: {new}). The Buy plan is back on.",
                        tags=["chart_with_upwards_trend"], email=True)

    def _row_out(self, r):
        f = r["f"]
        return {"symbol": r["symbol"], "name": r.get("name"), "sector": r.get("sector"),
                "score": r["score"], "parts": r["parts"], "flags": r["flags"],
                "price": round(f["price"], 2), "day_chg": f["day_chg"], "r1m": f["r1m"],
                "r3m": f["r3m"], "r6m": f["r6m"], "off_high": f["off_high"], "rsi": round(f["rsi"]),
                "atr_pct": f["atr_pct"], "earnings": self.earnings.get(r["symbol"])}

    def _spy_out(self, f):
        if not f:
            return None
        return {"price": round(f["price"], 2), "day_chg": f["day_chg"], "r1m": f["r1m"],
                "r3m": f["r3m"], "above_200d": bool(f["sma200"] and f["price"] > f["sma200"])}

    def _pick_out(self, r, extra):
        f = r["f"]
        out = self._row_out(r)
        out.update({"mcap": r.get("mcap"), "plan": r["plan"], "plan_source": "default",
                    "price_at_pick": round(f["price"], 2), "picked_at": iso(now_utc()),
                    "stats": {"rsi": round(f["rsi"]), "atr_pct": f["atr_pct"],
                              "sma50": f["sma50"], "sma200": f["sma200"],
                              "high252": f["high252"], "rel3m": f.get("rel3m"),
                              "updown": f["updown"], "vol_ratio": f.get("vol_ratio")}})
        out.update(extra)
        return out

    def _quant_picks(self, spy):
        return [self._pick_out(r, {"conviction": None, "thesis": scoring.rule_reason(r, spy),
                                   "catalysts": [], "risks": r["flags"], "horizon": "",
                                   "news": []})
                for r in self.shortlist[:config.TOP_N]]

    # ------------------------------------------------------------ AI
    def enrich(self, syms):
        out = {}
        for s in syms:
            c = self.enrich_cache.get(s, {})
            age = (now_utc() - c["at"]).total_seconds() / 60 if c else 1e9
            if age > 60:
                news = self.finnhub.company_news(s)
                if c.get("metrics") is not None and age < 24 * 60:
                    metrics, rec = c["metrics"], c["recommendation"]
                else:
                    metrics = self.finnhub.metrics(s)
                    rec = self.finnhub.recommendation(s)
                    if rec:
                        rec = {k: rec.get(k) for k in ("period", "strongBuy", "buy", "hold", "sell", "strongSell")}
                c = {"at": now_utc(), "news": news, "metrics": metrics, "recommendation": rec}
                self.enrich_cache[s] = c
            out[s] = dict(c, earnings=self.earnings.get(s))
        # Alpaca's news feed fills gaps when Finnhub has nothing for a symbol
        missing = [s for s in syms if not out[s]["news"]]
        if missing:
            try:
                for n in self.alpaca.news(missing, limit=50):
                    for s in n.get("symbols", []):
                        if s in out and len(out[s]["news"]) < 6:
                            out[s]["news"].append({"headline": n.get("headline"), "url": n.get("url"),
                                                   "source": n.get("source"),
                                                   "datetime": n.get("created_at")})
            except Exception as e:
                log.info("alpaca news: %s", e)
        return out

    def run_ai(self):
        self._status(ai_queued=False)
        if not self.shortlist:
            return
        today = dt.datetime.now(ET).date().isoformat()
        calls = self.meta.get("ai_calls", {})
        if calls.get(today, 0) >= config.AI_MAX_CALLS_PER_DAY:
            self._status(ai_note="daily AI limit reached; showing last write-ups")
            return
        self.meta["ai_calls"] = {today: calls.get(today, 0) + 1}
        self.meta["last_ai_attempt"] = iso(now_utc())
        self._save_json("meta.json", self.meta)
        self._status(ai_running=True)
        try:
            with costs.job("top10"):
                self._run_ai_inner()
        finally:
            self._status(ai_running=False)

    def _run_ai_inner(self):
        syms = [r["symbol"] for r in self.shortlist]
        enrich = self.enrich(syms)
        self._mark_affordable(self.shortlist)
        res = self.ai_runner(self.shortlist, self.spy_feat, enrich)
        by_sym = {r["symbol"]: r for r in self.shortlist}
        picks = []
        for i, p in enumerate(res["picks"]):
            r = by_sym[p["symbol"]]
            news = [{"headline": n.get("headline"), "url": n.get("url"), "source": n.get("source")}
                    for n in (enrich[p["symbol"]].get("news") or [])[:3]]
            extra = {k: p[k] for k in ("conviction", "thesis", "catalysts", "risks", "horizon",
                                       "plan", "plan_source")}
            extra["news"] = news
            extra["analysts"] = enrich[p["symbol"]].get("recommendation")
            out = self._pick_out(r, extra)
            out["rank"] = i + 1
            picks.append(out)
        self.meta["last_ai"] = iso(now_utc())
        self._save_json("meta.json", self.meta)
        self._publish(picks=picks, picks_source="ai", market_note=res.get("market_note", ""),
                      market_note_at=self.meta["last_ai"],
                      market_note_regime=(self.state.get("regime") or {}).get("level"))
        self._status(last_ai=self.meta["last_ai"], ai_note=None, ai_model=config.ANTHROPIC_MODEL,
                     ai_usage=res.get("usage"))
        log.info("AI picks: %s", ", ".join(p["symbol"] for p in picks))
        self._track([dict(symbol=p["symbol"], kind="ai_top10", price=p.get("price"),
                          stop=(p.get("plan") or {}).get("stop"), target=(p.get("plan") or {}).get("target"),
                          conviction=p.get("conviction")) for p in picks] +
                    [dict(symbol=q["symbol"], kind="screen", price=q.get("price"))
                     for q in (self.state.get("quant") or [])[:10]])

    # ------------------------------------------------------------ top pick
    def run_top_pick(self, slot):
        self._status(top_pick_queued=False)
        picks = self.state.get("picks") or []
        if not picks:
            return
        today = dt.datetime.now(ET).date().isoformat()
        runs = self.meta.get("top_pick_runs", {})
        if runs.get(today, 0) >= config.TOP_PICK_MAX_PER_DAY:
            self._status(top_pick_note=f"Daily review limit reached ({config.TOP_PICK_MAX_PER_DAY} per day); "
                                       "showing the last review", top_pick_note_at=iso(now_utc()))
            return
        self.meta["top_pick_runs"] = {today: runs.get(today, 0) + 1}
        self.meta["last_top_pick_attempt"] = iso(now_utc())
        self._save_json("meta.json", self.meta)
        self._status(top_pick_running=True, top_pick_note=None,
                     reviews_today=self.meta["top_pick_runs"][today], reviews_max=config.TOP_PICK_MAX_PER_DAY)
        if config.TRADING_ENABLED and config.ALPACA_KEY_ID:
            try:
                self.run_plan_review(slot, picks, today)
            finally:
                self._status(top_pick_running=False)
            return
        try:
            deep = toppick.gather(picks, self.history, self.alpaca, self.finnhub, self.sec,
                                  self.etf_feat, self.spy_feat)
            kwargs = {"runner": self.claude_runner} if self.claude_runner else {}
            res = toppick.run(picks, deep, self.state.get("spy"), self.state.get("market_note", ""),
                              regime=(self.state.get("regime") or {}).get("level"), **kwargs)
            res.update({"at": iso(now_utc()), "slot": slot, "date": today})
            if res["decision"] == "buy":
                p = next(x for x in picks if x["symbol"] == res["symbol"])
                res["price"], res["day_chg"] = p.get("price"), p.get("day_chg")
                res["deep"] = deep.get(res["symbol"], {})
                res["deep"].pop("last_30_closes", None)
                res["deep"].pop("last_30_volumes_k", None)
                for a in res["deep"].get("articles") or []:
                    a.pop("text", None)
            earlier = [x for x in (self.state.get("top_pick_today") or []) if x.get("date") == today]
            if self.state.get("top_pick") and self.state["top_pick"].get("date") == today:
                earlier.append({k: self.state["top_pick"].get(k) for k in
                                ("symbol", "decision", "slot", "at", "date", "price_at_pick", "headline")})
            self._publish(top_pick=res, top_pick_today=earlier[-3:])
            self._status(last_top_pick=res["at"])
            if res["decision"] == "buy":
                pl = res.get("plan") or {}
                alerts.send(f"Top Pick: {res['symbol']}", f"{res.get('headline', '')}\nBuy zone {pl.get('entry_low')}-"
                            f"{pl.get('entry_high')}, stop {pl.get('stop')}, target {pl.get('target')}.", tags=["star"])
            else:
                alerts.send("Top Pick: no buy today", res.get("no_buy_reason") or res.get("headline", ""),
                            priority="low", tags=["zzz"])
            log.info("top pick (%s): %s %s", slot, res["decision"], res.get("symbol"))
        finally:
            self._status(top_pick_running=False)

    def _plan_inputs(self):
        pf = trading.portfolio(self.alpaca)
        st = self.get_state()
        st["plan_review"] = None                          # size the plan fresh, before this review
        plan = sizing.buy_plan(pf, st, self.profiles)
        items = plan["items"][:5]
        waiting = trading.waiting_orders(self.alpaca)
        extras = []
        if waiting and not plan.get("paused"):
            # what the cash held by waiting pullback orders could buy instead, so the review can weigh it
            wid = {w["id"] for w in waiting}
            pf2 = dict(pf, pending=[o for o in pf.get("pending") or [] if o.get("id") not in wid])
            have = {i["symbol"] for i in items} | {w["symbol"] for w in waiting}
            try:
                extras = [dict(i, only_if_cancel=[w["symbol"] for w in waiting])
                          for i in sizing.buy_plan(pf2, st, self.profiles)["items"] if i["symbol"] not in have][:3]
            except Exception as e:
                log.info("freed-cash plan: %s", e)
        return pf, st, plan, items, waiting, extras

    def _market_days_since(self, iso_ts):
        if not iso_ts:
            return 99
        try:
            d = dt.datetime.fromisoformat(iso_ts).astimezone(ET).date()
        except ValueError:
            return 99
        today, n = dt.datetime.now(ET).date(), 0
        while d < today:
            d += dt.timedelta(days=1)
            n += d.weekday() < 5
        return n

    def review_reason(self, items, waiting, extras, regime):
        """Why the morning review is worth paying for today, or None (no AI call: nothing to decide).
        Over the monthly AI budget only a stock that fits right now, or an order about to expire, counts."""
        today = dt.datetime.now(ET).date()
        last = self.meta.get("last_full_review") or {}
        fresh = [i for i in items if not self._recently_decided(i)]
        if fresh:
            return f"{', '.join(i['symbol'] for i in fresh[:3])} fit{'s' if len(fresh) == 1 else ''} the account"
        for w in waiting:
            try:
                until = dt.date.fromisoformat(str(w.get("until"))[:10])
            except ValueError:
                until = None
            if until and (until - today).days <= 1:
                return f"the {w['symbol']} order expires {until.isoformat()}"
            if w.get("note"):
                return f"the {w['symbol']} order is held for review"
        if costs.over_budget():
            return None
        if regime and last.get("regime") and regime != last.get("regime"):
            return f"the market changed from {last['regime']} to {regime}"
        ex = sorted(i["symbol"] for i in extras)
        if ex and ex != sorted(last.get("extras") or []):
            return f"{', '.join(ex)} could replace a waiting order"
        if waiting and self._market_days_since(last.get("at")) >= config.REVIEW_EVERY_DAYS:
            return f"waiting orders haven't been reviewed for {config.REVIEW_EVERY_DAYS}+ market days"
        return None

    def _recently_decided(self, item):
        """Claude decided on this stock in the last 2 market days and its price hasn't moved more than
        half a daily range since: asking again would cost money for the same answer."""
        prev = (self.meta.get("review_memory") or {}).get(item["symbol"])
        if not prev or self._market_days_since(prev.get("at")) > 2:
            return False
        price = self.price_now(item["symbol"]) or item.get("entry")
        atr = (self.features_for(item["symbol"]) or {}).get("atr")
        if not (price and atr and prev.get("price")):
            return False
        return abs(price - prev["price"]) < 0.5 * atr

    def _remember_decisions(self, stocks, at):
        mem = self.meta.setdefault("review_memory", {})
        for s in stocks or []:
            sym = s.get("symbol")
            if sym:
                mem[sym] = {"at": at, "decision": s.get("decision"), "price": self.price_now(sym)}
        for k in [k for k, v in mem.items() if self._market_days_since(v.get("at")) > 5]:
            mem.pop(k, None)
        self._save_json("meta.json", self.meta)

    def run_plan_review(self, slot, picks, today):
        """Deep review of the stocks in the Buy plan (what the account can actually afford)."""
        with costs.job("plan_review"):
            return self._run_plan_review(slot, picks, today)

    def _run_plan_review(self, slot, picks, today):
        pf, st, plan, items, waiting, extras = self._plan_inputs()
        at = iso(now_utc())
        regime = (self.state.get("regime") or {}).get("level")
        if slot != "manual" and (items or waiting) and not plan.get("paused"):
            why = self.review_reason(items, waiting, extras, regime)
            if not why:
                note = ("Nothing to decide today (no stock fits, no order expiring, nothing new), so the "
                        "morning review was skipped to save AI cost.")
                self._status(review_skip_note=note, review_skip_at=at)
                trading.log_event("plan_review_skipped", "-", {}, result=note)
                log.info("plan review skipped: nothing to decide")
                return
            self._status(review_skip_note=None, review_reason=why)
        self.meta["last_full_review"] = {"at": at, "regime": regime, "extras": sorted(i["symbol"] for i in extras)}
        self._save_json("meta.json", self.meta)
        for w in waiting:
            r = next((x for x in ((self.state.get("plan_review") or {}).get("stocks") or []) if x["symbol"] == w["symbol"]), {})
            w["original_reason"] = r.get("wait_for") or r.get("headline")
        if not items and not waiting:
            reason = ("the market is in a downtrend, so new buys are paused" if plan.get("paused") else
                      "no room for new positions: cash or the risk limit is used up" if plan["skipped"] or picks
                      else "no candidates yet")
            self._publish(plan_review={"at": at, "date": today, "slot": slot, "summary": f"Nothing to review: {reason}.",
                                       "stocks": [], "model": None},
                          top_pick={"decision": "none", "headline": "Nothing in the Buy plan to review",
                                    "no_buy_reason": reason, "at": at, "date": today, "slot": slot})
            self._status(last_top_pick=at)
            log.info("plan review skipped: %s", reason)
            return
        by_sym = {p["symbol"]: p for p in picks}
        reviewing = items + extras
        deep_syms = [{"symbol": i["symbol"], "sector": i.get("sector")} for i in reviewing] + \
                    [{"symbol": w["symbol"], "sector": (self.profiles.get(w["symbol"]) or {}).get("sector")} for w in waiting]
        deep = toppick.gather(deep_syms, self.history,
                              self.alpaca, self.finnhub, self.sec, self.etf_feat, self.spy_feat)
        kwargs = {"runner": self.claude_runner} if self.claude_runner else {}
        if not reviewing and config.SAVE_WHEN_FULL:
            # nothing new fits: only the waiting pullback orders need a look, so use the cheaper check
            kwargs.update(model=config.LIGHT_REVIEW_MODEL, max_searches=config.LIGHT_REVIEW_SEARCHES)
        res = toppick.run_plan(reviewing, by_sym, deep, self.state.get("spy"), self.state.get("market_note", ""),
                               regime=(self.state.get("regime") or {}).get("level"), waiting=waiting,
                               holdings=self._holdings_brief(pf), **kwargs)
        for d in res.get("waiting_decisions") or []:
            if d["action"] != "cancel":
                continue
            w = next(x for x in waiting if x["symbol"] == d["symbol"])
            try:
                trading.cancel(self.alpaca, w["id"])
                trading.log_event("wait_canceled_by_review", w["symbol"], {"limit": w["limit"]}, result=d["reason"])
                alerts.send(f"Pullback order canceled: {w['symbol']}", f"The morning review canceled your {w['symbol']} "
                            f"limit order at {alerts.money(w['limit'])}. Why: {d['reason']}", tags=["x"], email=True)
            except Exception as e:
                self._error("canceling a pullback order", e)
        for w in waiting:
            if w.get("armed") and w.get("note"):
                trading.update_armed(w["symbol"], cleared=at)   # kept by Claude: free to be sent now
        # a stock that only fits if a waiting order is canceled can only be BUY NOW if one actually was
        canceled = {d["symbol"] for d in res.get("waiting_decisions") or [] if d["action"] == "cancel"}
        extra_syms = {e["symbol"] for e in extras}
        for x in res["stocks"]:
            if x["symbol"] in extra_syms and x["decision"] == "buy_now" and not canceled:
                x["decision"] = "wait"
                x["wait_for"] = "cash held by a waiting pullback order (the review kept that order)"
                x.setdefault("rule_notes", []).append("Needs the cash of a waiting order that was kept, so not a buy today.")
        res.update({"at": at, "date": today, "slot": slot})
        first = next((x for x in res["stocks"] if x["decision"] == "buy_now"), None)
        if first:
            p = by_sym.get(first["symbol"], {})
            tp = dict(first, decision="buy", at=at, date=today, slot=slot, sources=res["sources"],
                      price=p.get("price"), day_chg=p.get("day_chg"), price_at_pick=p.get("price"),
                      model=res["model"])
        else:
            tp = {"decision": "none", "headline": res["summary"], "no_buy_reason": res["summary"],
                  "at": at, "date": today, "slot": slot, "model": res["model"]}
        self._publish(plan_review=res, top_pick=tp)
        self._status(last_top_pick=at)
        try:
            self._remember_decisions(res.get("stocks"), at)
        except Exception as e:
            log.info("review memory: %s", e)
        item_by = {i["symbol"]: i for i in reviewing}
        kind_of = {"buy_now": "buy_now", "wait": "wait", "skip": "skip"}
        self._track([dict(symbol=x["symbol"], kind=kind_of.get(x["decision"]),
                          price=self.price_now(x["symbol"]) or (by_sym.get(x["symbol"]) or {}).get("price")
                          or item_by.get(x["symbol"], {}).get("entry"),
                          stop=(x.get("plan") or {}).get("stop") or item_by.get(x["symbol"], {}).get("stop"),
                          target=(x.get("plan") or {}).get("target") or item_by.get(x["symbol"], {}).get("target"),
                          wait_limit=x.get("wait_limit"), wait_until=x.get("wait_until"),
                          conviction=x.get("conviction") or (by_sym.get(x["symbol"]) or {}).get("conviction"),
                          headline=x.get("headline"), model=res.get("model"))
                     for x in res["stocks"]])
        buys = [x["symbol"] for x in res["stocks"] if x["decision"] == "buy_now"]
        waits = [x["symbol"] for x in res["stocks"] if x["decision"] == "wait"]
        skips = [x["symbol"] for x in res["stocks"] if x["decision"] == "skip"]
        parts = ([f"Buy now: {', '.join(buys)}"] if buys else []) + ([f"Wait: {', '.join(waits)}"] if waits else []) + \
                ([f"Skip: {', '.join(skips)}"] if skips else [])
        alerts.send("Buy plan reviewed", " · ".join(parts) + ("\n" + res["summary"] if res["summary"] else ""), tags=["star"])
        log.info("plan review (%s): %s", slot, parts)
        try:
            self.auto_place(today)
        except Exception as e:
            self._error("automatic buy orders", e)

    AUTO_BLOCK = ("below Stock Scout's", "Stop is only", "Market downtrend", "Earnings on",
                  "above the plan's buy zone", "No stop-loss", "that's a wide stop")

    def auto_place(self, today):
        """After a plan review: place the orders Claude approved (BUY NOW, or WAIT with a pullback price),
        exactly as the Buy plan sizes them. Never a rule-only row. Paper only unless AUTO_BUY_LIVE.
        Each order goes through the same checks as the Trade form and is skipped on any rule warning."""
        if not (config.AUTO_BUY and config.TRADING_ENABLED and config.ALPACA_KEY_ID):
            return []
        if config.TRADING_MODE != "paper" and not config.AUTO_BUY_LIVE:
            log.info("automatic buys: live account and AUTO_BUY_LIVE is off")
            return []
        done_today = (self.meta.get("auto_buys") or {}).get(today, [])
        placed, notes, tried = [], [], set()
        # armed orders reserve nothing, so arming one can make room for the next stock: re-size the plan
        # and go again until a pass places nothing new
        for _pass in range(3):
            pf = trading.portfolio(self.alpaca)
            plan = sizing.buy_plan(pf, self.get_state(), self.profiles)
            if plan.get("paused"):
                break
            n_before = len(placed)
            self._auto_pass(plan, today, done_today, placed, notes, tried)
            if len(placed) == n_before:
                break
        if placed:
            self.meta["auto_buys"] = {today: list(done_today) + placed}
            self._save_json("meta.json", self.meta)
        if notes:
            alerts.send("Automatic orders: some skipped", "\n".join(notes), priority="low", tags=["warning"])
        log.info("automatic buys: placed %s; %s", placed, notes)
        return placed

    def _auto_pass(self, plan, today, done_today, placed, notes, tried):
        for i in plan["items"]:
            rv = i.get("review") or {}
            sym = i["symbol"]
            if rv.get("rule") or rv.get("decision") not in ("buy_now", "wait") or sym in done_today \
                    or sym in tried or sym in placed:
                continue
            tried.add(sym)
            if len(done_today) + len(placed) >= config.AUTO_BUY_MAX_PER_DAY:
                notes.append(f"{sym}: daily limit of {config.AUTO_BUY_MAX_PER_DAY} automatic orders reached")
                break
            if rv["decision"] == "wait":
                if not (rv.get("wait_limit") and rv.get("wait_until")):
                    continue                      # a WAIT without a price is for the next review
                params = {"symbol": sym, "qty": i["shares"], "limit": rv["wait_limit"], "stop": i["stop"],
                          "target": i["target"], "entry": "wait", "expires": rv["wait_until"]}
            else:
                params = {"symbol": sym, "qty": i["shares"], "limit": i["entry"], "stop": i["stop"],
                          "target": i["target"], "entry": "day"}
            ctx = self.trade_context(sym)
            # Claude's review sets this order's buy zone; the top 10 card's zone can be a day old
            top = i.get("entry_high") or i.get("entry")
            if top:
                ctx["plan"] = dict(ctx.get("plan") or {}, entry_low=i.get("entry_low") or top,
                                   entry_high=max(top, params["limit"]))
            pv = trading.preview(self.alpaca, params, ctx)
            bad = pv["errors"] + [w for w in pv["warnings"] if any(b in w for b in self.AUTO_BLOCK)]
            if bad and all("Stop is only" in b for b in bad):
                wider = self._widen_stop(params, ctx)
                if wider:
                    params = wider
                    pv = trading.preview(self.alpaca, params, ctx)
                    bad = pv["errors"] + [w for w in pv["warnings"] if any(b in w for b in self.AUTO_BLOCK)]
            if params["entry"] == "wait" and config.ARM_ORDERS and not self._near_limit(sym, params["limit"]):
                # hold it here; its cash stays in the core fund until the price comes close
                bad = [e for e in bad if "buying power" not in e]
                if bad:
                    notes.append(f"{sym}: not armed. {bad[0]}")
                    trading.log_event("auto_buy_skipped", sym, params, result=bad[0])
                    continue
                trading.arm(params, "from Claude's review")
                exits.remember_plan(sym, ctx)
                trading.log_event("auto_buy", sym, params, result="armed")
                alerts.send(f"Order placed: {sym}",
                            f"{params['qty']} share(s), pullback to {alerts.money(params['limit'])}, good through "
                            f"{params['expires']}. Stop {alerts.money(params['stop'])}, target "
                            f"{alerts.money(params['target'])}. Held by Stock Scout and sent to Alpaca when the price "
                            f"comes within {config.ARM_PCT:g}% of the limit, so its cash stays in "
                            f"{config.CORE_ETF} until then. Cancel it on the site if you disagree.", tags=["shopping_cart"])
                placed.append(sym)
                continue
            if bad:
                notes.append(f"{sym}: not placed. {bad[0]}")
                trading.log_event("auto_buy_skipped", sym, params, result=bad[0])
                continue
            try:
                res = trading.place(self.alpaca, params, ctx)
                exits.remember_plan(sym, ctx)
            except Exception as e:
                notes.append(f"{sym}: Alpaca refused the order ({e})")
                continue
            trading.log_event("auto_buy", sym, params, result=(res.get("order") or {}).get("id"))
            n = pv.get("numbers") or {}
            kind = (f"pullback order at {alerts.money(params['limit'])}, good through {params['expires']}"
                    if params["entry"] == "wait" else f"buy at up to {alerts.money(params['limit'])}, today only")
            alerts.send(f"Order placed: {sym}",
                        f"{params['qty']} share(s), {kind}. Stop {alerts.money(params['stop'])}, target "
                        f"{alerts.money(params['target'])}. Risk {alerts.money(n.get('risk') or 0)}. Placed automatically "
                        "from Claude's review; cancel it on the site if you disagree.", tags=["shopping_cart"])
            placed.append(sym)

    def top_pick_due(self, is_open):
        if self.force_top_pick:
            return "manual"
        if not is_open:
            return None
        now_et = dt.datetime.now(ET)
        done = self.meta.get("top_pick_slots", {}).get(now_et.date().isoformat(), [])
        for slot in config.TOP_PICK_TIMES_ET:
            hh, mm = (int(x) for x in slot.split(":"))
            if now_et.hour * 60 + now_et.minute >= hh * 60 + mm and slot not in done:
                return slot
        return None

    # ------------------------------------------------------------ trading
    def trading_housekeeping(self, is_open):
        """Fill alerts; after each session closes, cancel unfilled 'today only' buys placed before
        that close and send the daily summary."""
        try:
            self.watch_fills()
        except Exception as e:
            log.info("fill watch: %s", e)
        if is_open:
            if self.meta.get("session_close") != self.clock.get("next_close"):
                self.meta["session_close"] = self.clock.get("next_close")
                self._save_json("meta.json", self.meta)
            return
        sc = self.meta.get("session_close")
        if sc and now_utc() > parse_ts(sc) and self.meta.get("cleanup_done") != sc:
            try:
                self.check_missed_pullbacks(parse_ts(sc).astimezone(ET).date().isoformat())
            except Exception as e:
                log.info("missed pullback check: %s", e)
            canceled = trading.cancel_stale_day_entries(self.alpaca, parse_ts(sc))
            expired = trading.cancel_expired_wait_orders(self.alpaca, parse_ts(sc).astimezone(ET).date() + dt.timedelta(days=1))
            canceled += [f"{s} (pullback order expired)" for s in expired]
            self.meta["cleanup_done"] = sc
            self._save_json("meta.json", self.meta)
            try:
                tracker.update(self.alpaca)
            except Exception as e:
                log.warning("track record update failed: %s", e)
            try:
                for sym, msg in exits.check_watch(self._at_official_close(trading.portfolio(self.alpaca)["positions"])):
                    alerts.send(f"{sym}: early-exit trigger hit", f"{sym} {msg}. Claude set this trigger in its "
                                "last review. The next midday review will sell it or explain why not. "
                                "You can also sell it yourself with Sell now.", priority="high",
                                tags=["warning"], email=True)
            except Exception as e:
                log.warning("watch check failed: %s", e)
            try:
                self.daily_summary(canceled)
            except Exception as e:
                self._error("daily summary", e)

    def features_for(self, sym):
        """Latest features for any symbol (positions may be outside the screened universe)."""
        if sym in self.feat_cache:
            return self.feat_cache[sym]
        try:
            if sym not in self.history:
                end = now_utc() - dt.timedelta(minutes=16)
                bars = self.alpaca.daily_bars([sym], end - dt.timedelta(days=400), end).get(sym) or []
                if len(bars) < 130:
                    return None
                self.history[sym] = {k: np.array([x[k] for x in bars], float) for k in ("c", "h", "l", "v")}
                self.history[sym]["last_date"] = bars[-1]["t"][:10]
            sn = self._snap((self.alpaca.snapshots([sym]) or {}).get(sym))
            h = self.history[sym]
            if sn:
                sn["is_new_day"] = sn["day_date"] > h["last_date"] if sn["day_date"] else False
            f = scoring.features(h, sn, self.session_fraction(), self.spy_feat)
            self.feat_cache[sym] = f
            return f
        except Exception as e:
            log.info("features_for %s: %s", sym, e)
            return None

    def _top10_worth_refreshing(self):
        """Before the morning review: rewrite the top 10 only if the review will run, or the list is
        getting old (it feeds the track record and the comparison). Saves the call on idle days."""
        if not (config.TRADING_ENABLED and config.ALPACA_KEY_ID):
            return True
        age = self._market_days_since(self.meta.get("last_ai"))
        if age >= (5 if costs.over_budget() else 2):
            return True
        if costs.over_budget():
            return False
        try:
            pf, st, plan, items, waiting, extras = self._plan_inputs()
        except Exception:
            return True
        if plan.get("paused"):
            return False
        return bool(self.review_reason(items, waiting, extras, (self.state.get("regime") or {}).get("level")))

    def _ai_ran_today(self):
        last = self.meta.get("last_ai")
        if not last:
            return False
        try:
            return dt.datetime.fromisoformat(last).astimezone(ET).date() == dt.datetime.now(ET).date()
        except ValueError:
            return False

    def _nothing_fits(self):
        """True when the Buy plan has no room for any new stock (cash or risk room used up)."""
        if not (config.SAVE_WHEN_FULL and config.TRADING_ENABLED and config.ALPACA_KEY_ID):
            return False
        try:
            pf = trading.portfolio(self.alpaca)
            return not sizing.buy_plan(pf, self.get_state(), self.profiles)["items"]
        except Exception:
            return False

    def _mark_affordable(self, rows):
        """Tell the AI which candidates this account could hold at least one share of."""
        try:
            snap = sizing.account_snapshot(trading.portfolio(self.alpaca)) if self.alpaca else None
        except Exception as e:
            log.info("affordability: %s", e)
            snap = None
        for r in rows:
            r["fits_account"] = not (snap and sizing.too_expensive(snap, r.get("plan") or {}))

    def _early_review_reason(self, now_et):
        """A holding down EARLY_REVIEW_DROP_PCT or more today, 15+ minutes after the open."""
        if now_et.hour * 60 + now_et.minute < 9 * 60 + 45 or config.EARLY_REVIEW_DROP_PCT <= 0:
            return None
        try:
            pos = trading.portfolio(self.alpaca)["positions"]
        except Exception:
            return None
        hits = [p for p in pos if (p.get("day_pct") or 0) * 100 <= -config.EARLY_REVIEW_DROP_PCT]
        if not hits:
            return None
        return ", ".join(f"{p['symbol']} is down {abs(p['day_pct']) * 100:.1f}% today" for p in hits)

    def _near_limit(self, sym, limit, pct=None):
        price = self.price_now(sym)
        pct = config.ARM_PCT if pct is None else pct
        return bool(price) and price <= float(limit) * (1 + pct / 100)

    def _widen_stop(self, params, ctx):
        """Claude's stop is tighter than the 1.5x daily-range minimum: move it to the minimum and buy fewer
        shares so the dollars at risk don't grow. Only if the trade still meets the reward:risk rule."""
        import math
        atr = (ctx or {}).get("atr")
        lim, stop, tgt, qty = params["limit"], params["stop"], params.get("target"), int(params["qty"])
        if not atr or not tgt:
            return None
        new_stop = math.floor((lim - config.MIN_STOP_ATR * atr) * 100) / 100
        if new_stop <= 0 or new_stop >= stop:
            return None
        new_qty = int(qty * (lim - stop) / (lim - new_stop))
        if new_qty < 1 or (tgt - lim) / (lim - new_stop) < config.MIN_REWARD_RISK:
            return None
        trading.log_event("stop_widened", params["symbol"], {"stop": stop, "new_stop": new_stop, "qty": qty,
                                                             "new_qty": new_qty},
                          result="stop moved to the 1.5x daily-range minimum; fewer shares, same risk")
        return dict(params, stop=new_stop, qty=new_qty)

    def _stale_order(self, sym, limit, expires, today):
        """A pullback order far above its limit with little time left almost never fills."""
        try:
            left = 0
            d, end = today, dt.date.fromisoformat(str(expires)[:10])
            while d < end:
                d += dt.timedelta(days=1)
                left += d.weekday() < 5
        except (TypeError, ValueError):
            return False
        atr = (self.features_for(sym) or {}).get("atr")
        price = self.price_now(sym)
        return bool(atr and price and left <= config.STALE_DAYS_LEFT and price > limit + config.STALE_ATR * atr)

    def _room_for(self, a):
        """Before sending an armed order: is there risk room and cash for it now? None if yes,
        else the reason (it then waits; others that fit go first)."""
        pf = trading.portfolio(self.alpaca)
        snap = sizing.account_snapshot(pf)
        risk = a["qty"] * (a["limit"] - a["stop"])
        if snap["open_risk"] + risk > snap["equity"] * config.MAX_TOTAL_RISK_PCT / 100 + 0.01:
            return (f"no risk room: {snap['open_risk'] + risk:.2f} would be over the "
                    f"{config.MAX_TOTAL_RISK_PCT:g}% limit")
        reserve = snap["equity"] * config.CASH_RESERVE_PCT / 100
        if snap["cash"] - snap["pending_cost"] - reserve < a["qty"] * a["limit"] - 0.01:
            return "not enough cash after the orders already at Alpaca and the cash reserve"
        held = {p["symbol"] for p in pf["positions"]}
        if a["symbol"] in held:
            return "already owned"
        sec = (self.profiles.get(a["symbol"]) or {}).get("sector")
        if sec and sec in {(self.profiles.get(s) or {}).get("sector") for s in held}:
            return f"already own a {sec} stock"
        return None

    def manage_armed(self, is_open):
        """Every exit check while the market is open: send armed pullback orders to Alpaca once the price
        is within ARM_PCT of the limit; pull back sent ones that have drifted DISARM_PCT above it (frees
        their cash for the core fund). Prices here are about 15 minutes delayed, hence the margins."""
        if not (config.ARM_ORDERS and is_open and config.TRADING_ENABLED and config.ALPACA_KEY_ID):
            return {"sent": [], "rearmed": []}
        sent, rearmed = [], []
        today = dt.datetime.now(ET).date()
        for a in sorted(trading.load_armed(), key=lambda x: (x.get("rank") or 99, x.get("created") or "")):
            sym = a["symbol"]
            if self._stale_order(sym, a["limit"], a.get("expires"), today):
                trading.disarm(sym, "stale: far above its limit with little time left")
                trading.log_event("wait_canceled", sym, {"limit": a["limit"]},
                                  result="far above its limit with little time left; canceled to free room")
                continue
            if not self._near_limit(sym, a["limit"]):
                continue
            price = self.price_now(sym)
            if price <= a["stop"]:
                trading.disarm(sym, f"price {price:.2f} fell to or below the stop")
                alerts.send(f"Pullback order canceled: {sym}",
                            f"{sym} fell to {alerts.money(price)}, at or below the planned stop "
                            f"{alerts.money(a['stop'])}, so the trade no longer makes sense. The order was "
                            f"canceled and never sent; nothing was bought.", tags=["x"])
                continue
            if price < a["limit"] * (1 - config.HOLD_PCT / 100) and not a.get("cleared"):
                if not a.get("held"):
                    trading.update_armed(sym, held=iso(now_utc()))
                    trading.log_event("armed_held", sym, {"limit": a["limit"], "price": price},
                                      result="fell well below the limit; held for the morning review")
                    alerts.send(f"Pullback order held: {sym}",
                                f"{sym} dropped to {alerts.money(price)}, well below the {alerts.money(a['limit'])} "
                                f"limit. A fast drop can mean bad news, so the order was not sent. Claude "
                                f"looks at it in the next morning review and either sends it or cancels it.",
                                priority="low", tags=["hourglass"])
                continue
            params = {"symbol": sym, "qty": a["qty"], "limit": a["limit"], "stop": a["stop"],
                      "target": a.get("target"), "entry": "wait", "expires": a.get("expires")}
            room = self._room_for(a)
            if room:
                if not a.get("waiting_room"):
                    trading.update_armed(sym, waiting_room=iso(now_utc()))
                    trading.log_event("armed_no_room", sym, {"limit": a["limit"]}, result=room)
                continue
            ctx = self.trade_context(sym)
            pv = trading.preview(self.alpaca, params, ctx)
            if pv["errors"] and not all("buying power" in e for e in pv["errors"]):
                trading.log_event("armed_send_failed", sym, params, result=pv["errors"][0])
                continue
            try:
                trading.place(self.alpaca, params, ctx)
            except Exception as e:
                trading.log_event("armed_send_failed", sym, params, error=str(e))
                continue
            trading.disarm(sym, "sent to Alpaca")
            sent.append(sym)
            self.meta.setdefault("armed_sent", []).append({"date": iso(now_utc())[:10], "symbol": sym})
            alerts.send(f"Pullback order sent: {sym}",
                        f"{sym} is near {alerts.money(a['limit'])}, so the order is now live at Alpaca "
                        f"({a['qty']} share(s), stop {alerts.money(a['stop'])}).", priority="low", tags=["hourglass"])
        pf = trading.portfolio(self.alpaca)
        for o in pf["pending"]:
            if o.get("armed") or not (o.get("client_order_id") or "").startswith("ss-w"):
                continue
            lim = float(o.get("limit_price") or 0)
            if lim and self._stale_order(o["symbol"], lim, o.get("wait_until"), today):
                try:
                    trading.cancel(self.alpaca, o["id"])
                    trading.log_event("wait_canceled", o["symbol"], {"limit": lim},
                                      result="far above its limit with little time left; canceled to free room")
                except Exception as e:
                    log.info("stale cancel %s: %s", o["symbol"], e)
                continue
            price = self.price_now(o["symbol"])
            if not (lim and price and price >= lim * (1 + config.DISARM_PCT / 100)) or not o.get("stop"):
                continue
            try:
                trading.cancel(self.alpaca, o["id"])
            except Exception as e:
                log.info("re-arm %s: %s", o["symbol"], e)
                continue
            trading.arm({"symbol": o["symbol"], "qty": int(float(o["qty"])), "limit": lim,
                         "stop": o["stop"]["price"], "target": (o.get("target") or {}).get("price"),
                         "expires": o.get("wait_until")}, f"price {price:.2f} drifted above the limit")
            rearmed.append(o["symbol"])
        if sent or rearmed:
            log.info("armed orders: sent %s, re-armed %s", sent, rearmed)
        return {"sent": sent, "rearmed": rearmed}

    def check_missed_pullbacks(self, day):
        """After the close: an armed order whose stock traded at or below its limit today but was never
        sent is a pullback the old resting order would have caught. Counted so we can see what arming costs."""
        armed = trading.load_armed()
        if not armed:
            return []
        snaps = self.alpaca.snapshots([a["symbol"] for a in armed]) or {}
        missed = []
        for a in armed:
            bar = (snaps.get(a["symbol"]) or {}).get("dailyBar") or {}
            low = bar.get("l")
            if low is not None and float(low) <= a["limit"]:
                rec = {"date": day, "symbol": a["symbol"], "limit": a["limit"], "low": float(low),
                       "close": bar.get("c"), "held": bool(a.get("held"))}
                self.meta.setdefault("armed_missed", []).append(rec)
                trading.log_event("armed_missed", a["symbol"], rec,
                                  result="traded at or below the limit but the order was not sent")
                missed.append(a["symbol"])
        self._save_json("meta.json", self.meta)
        return missed

    def rebalance_core(self, is_open):
        """About once an hour while the market is open: put idle cash (beyond the cash reserve and what
        waiting orders need) into the core S&P 500 fund. Buys sell from it as needed (trading.ensure_cash)."""
        if not (config.CORE_ENABLED and is_open and config.TRADING_ENABLED and config.ALPACA_KEY_ID):
            return None
        if self._minutes_since("last_core_check") < 60:
            return None
        self.meta["last_core_check"] = iso(now_utc())
        pf = trading.portfolio(self.alpaca)
        if any(o["symbol"] == config.CORE_ETF for o in self.alpaca.open_orders()):
            return None                                  # a core order is still working
        a = pf["account"]
        reserve = a["equity"] * config.CASH_RESERVE_PCT / 100
        idle = min(a["buying_power"], a["cash"] - sizing.account_snapshot(dict(
            pf, core=None, pending=[o for o in pf["pending"] if not o.get("armed")]))["pending_cost"]) - reserve
        # armed orders hold no cash: theirs stays in the fund until they are sent
        if idle >= config.CORE_MIN_TRADE:
            trading.core_trade(self.alpaca, "buy", idle - 1, "idle cash")
            log.info("core: parked $%.2f in %s", idle - 1, config.CORE_ETF)
            return round(idle - 1, 2)
        return 0.0

    def bench_closes(self, start, symbols):
        """{symbol: (close before start, latest price)} for the extra scorecard yardsticks."""
        c = self.meta.get("bench_base") or {}
        if c.get("start") != start or set(c.get("base", {})) != set(symbols):
            d0 = dt.date.fromisoformat(start)
            bars = self.alpaca.daily_bars(symbols, dt.datetime.combine(d0 - dt.timedelta(days=10), dt.time(), UTC),
                                          now_utc() - dt.timedelta(minutes=16))
            base = {}
            for sym in symbols:
                b = bars.get(sym) or []
                before = [x for x in b if x["t"][:10] < start]
                base[sym] = (before[-1] if before else (b[0] if b else {})).get("c")
            c = {"start": start, "base": base}
            self.meta["bench_base"] = c
            self._save_json("meta.json", self.meta)
        snaps = self.alpaca.snapshots(symbols) or {}
        out = {}
        for sym in symbols:
            sn = snaps.get(sym) or {}
            now = (sn.get("latestTrade") or {}).get("p") or (sn.get("dailyBar") or {}).get("c")
            out[sym] = (c["base"].get(sym), now)
        return out

    def manage_exits(self, is_open):
        if is_open and self._minutes_since("last_exit_check") >= config.SCAN_MINUTES:
            if self._minutes_since("last_scan") >= 5:
                self.feat_cache = {}      # stale: recompute from fresh snapshots
            acted = exits.run_rules(self.alpaca, self.features_for,   # estimated dates are too rough for rules
                                    {k: v for k, v in self.earnings.items() if "estimated" not in v})
            for d in getattr(exits.run_rules, "last_details", []):
                parts = []
                if d["stop"][0] != d["stop"][1]:
                    parts.append(f"stop {alerts.money(d['stop'][0])} -> {alerts.money(d['stop'][1])}")
                if d["target"][0] != d["target"][1]:
                    parts.append(f"target {alerts.money(d['target'][0])} -> {alerts.money(d['target'][1])}")
                alerts.send(f"{d['symbol']}: {', '.join(parts)}", d["note"], priority="low", tags=["arrow_up"])
            for sym, rec in exits.load().items():       # positions bought before this feature
                if not rec.get("plan_at_buy"):
                    ctx = self.trade_context(sym)
                    if ctx.get("plan"):
                        exits.remember_plan(sym, ctx)
            self.meta["last_exit_check"] = iso(now_utc())
            self._save_json("meta.json", self.meta)
            self._status(last_exit_check=self.meta["last_exit_check"])
            if acted:
                log.info("exit rules adjusted: %s", acted)
        if not config.ANTHROPIC_API_KEY:
            return
        if not config.POSITION_REVIEW_ENABLED:
            if self.force_swaps and config.SWAP_REVIEW_ENABLED:
                self.force_swaps = False
                self.run_swaps()
            return
        now_et = dt.datetime.now(ET)
        hh, mm = (int(x) for x in config.POSITION_REVIEW_TIME_ET.split(":"))
        today = now_et.date().isoformat()
        due_at = hh * 60 + mm
        try:            # early-close days (e.g. Dec 24): review an hour before the actual close
            close_et = parse_ts(self.clock["next_close"]).astimezone(ET)
            if close_et.date() == now_et.date():
                due_at = min(due_at, close_et.hour * 60 + close_et.minute - 60)
        except (KeyError, TypeError, ValueError):
            pass
        due = (is_open and now_et.hour * 60 + now_et.minute >= due_at and
               self.meta.get("review_done") != today)
        early = None
        if not due and is_open and self.meta.get("early_review") != today and self.meta.get("review_done") != today:
            early = self._early_review_reason(now_et)
        if due or self.force_review or early:
            manual = self.force_review
            self.force_review = False
            if due:
                self.meta["review_done"] = today        # only the scheduled run counts as the daily review
            if early:
                self.meta["early_review"] = today
                alerts.send("Early position review", f"{early}. Claude is reviewing your positions now "
                            "instead of waiting for the afternoon.", tags=["warning"])
            self._save_json("meta.json", self.meta)
            self._status(review_running=True, review_queued=False)
            retrying = False
            try:
                kwargs = {"runner": self.claude_runner} if self.claude_runner else {}
                with costs.job("position_review"):
                    res = exits.ai_review(self.alpaca, self.features_for, self.earnings, self.finnhub,
                                          research_fn=lambda ps: swaps.holding_research(self, ps),
                                          regime=(self.state.get("regime") or {}).get("level"),
                                          force=bool(early) or manual,
                                          lean=costs.over_budget(), **kwargs)
                self._status(review_skipped=res.get("skipped"))
                self._status(last_review=iso(now_utc()), last_review_actions=res.get("actions"))
                for n in res.get("notes") or []:
                    if n["action"] == "sold":
                        alerts.send(f"AI sold {n['symbol']}", f"Sold {n['qty']:g} shares at about "
                                    f"{alerts.money(n['price'])} (P&L {alerts.money(n['pl'])}). Why: {n['reason']}",
                                    priority="high", tags=["robot", "outbox_tray"], email=True)
                    else:
                        alerts.send(f"AI adjusted {n['symbol']} exits",
                                    f"stop {n['stop'][0]} -> {n['stop'][1]}, target {n['target'][0]} -> {n['target'][1]}. "
                                    f"{n['reason']}", tags=["robot"])
                log.info("AI position review: %s", res)
            except Exception as e:
                self._error("AI position review", e)
                # retry the scheduled review once at the next check instead of skipping the day
                if due and self.meta.get("review_retry") != today:
                    self.meta["review_retry"] = today
                    self.meta.pop("review_done", None)
                    self._save_json("meta.json", self.meta)
                    retrying = True
            finally:
                self._status(review_running=False)
            if config.SWAP_REVIEW_ENABLED and not retrying:
                self.force_swaps = True          # swap ideas right after the daily review
        if self.force_swaps and config.SWAP_REVIEW_ENABLED:
            self.force_swaps = False
            self.run_swaps()

    def run_swaps(self):
        self._status(swaps_running=True, swaps_queued=False)
        try:
            kwargs = {"runner": self.claude_runner} if self.claude_runner else {}
            before = {h["symbol"]: (h["verdict"], h.get("swap_to"))
                      for h in ((self.state.get("swaps") or {}).get("holdings") or [])}
            if costs.over_budget() and not self.force_swaps_manual:
                log.info("swap review skipped: monthly AI budget reached")
                return
            with costs.job("swaps"):
                res = swaps.review(self, **kwargs)
            if res.get("no_ai"):
                # nothing worth asking about: keep showing the last real comparison, with today's note
                prev = dict(self.state.get("swaps") or {}) or res
                prev["note"], prev["note_at"] = res["summary"], res["at"]
                self._publish(swaps=prev)
                log.info("swap review: %s", res["summary"])
                return
            try:
                done = self.auto_swap(res)
            except Exception as e:
                done = []
                self._error("automatic swap", e)
            for h in res.get("holdings") or []:
                if h["symbol"] in done:
                    h["auto"] = done[h["symbol"]]
            self._publish(swaps=res)
            for h in res.get("holdings") or []:
                if h["symbol"] in done:
                    continue
                if h["verdict"] == "swap" and before.get(h["symbol"]) != ("swap", h["swap_to"]):
                    alerts.send(f"Swap idea: {h['symbol']} -> {h['swap_to']}", h["reason"], tags=["arrows_counterclockwise"])
            log.info("swap review: %s", res.get("summary"))
        except Exception as e:
            self._error("swap review", e)
        finally:
            self.force_swaps_manual = False
            self._status(swaps_running=False)

    def auto_swap(self, res):
        """Carry out Claude's swap verdicts: sell the holding, then buy the replacement sized by the same
        rules as the Buy plan (risk per trade, total risk, one-stock limit, one per industry, reward:risk).
        Everything is checked BEFORE selling; if the buy would be blocked, nothing is sold.
        Returns {held_symbol: what happened}."""
        from . import sizing, toppick
        out = {}
        if not (config.AUTO_SWAP and config.TRADING_ENABLED and config.ALPACA_KEY_ID):
            return out
        if config.TRADING_MODE != "paper" and not config.AUTO_BUY_LIVE:
            return out
        if not (self.clock or {}).get("is_open"):
            return out
        regime = (self.state.get("regime") or {}).get("level")
        if regime == "downtrend" and config.PAUSE_BUYS_IN_DOWNTREND:
            return out
        today = now_utc().astimezone(ET).date()
        done_today = (self.meta.get("auto_swaps") or {}).get(today.isoformat(), [])
        for h in res.get("holdings") or []:
            if h.get("verdict") != "swap" or not h.get("swap_to"):
                continue
            sym, to, plan = h["symbol"], h["swap_to"], h.get("swap_plan") or {}
            if len(done_today) >= config.AUTO_SWAP_MAX_PER_DAY:
                out[sym] = f"not done: daily limit of {config.AUTO_SWAP_MAX_PER_DAY} automatic swap(s) reached"
                continue
            why = self._swap_blocker(h, plan)
            pf = trading.portfolio(self.alpaca)
            held = next((p for p in pf["positions"] if p["symbol"] == sym), None)
            if not why and not held:
                why = f"{sym} is no longer held"
            params = None
            if not why:
                # size the replacement as if the holding were already sold
                rest = [p for p in pf["positions"] if p["symbol"] != sym]
                acct = dict(pf["account"], cash=float(pf["account"]["cash"]) + float(held.get("value") or 0))
                snap = sizing.account_snapshot(dict(pf, positions=rest, account=acct))
                sectors = {p["symbol"]: (self.profiles.get(p["symbol"]) or {}).get("sector") for p in rest}
                sug = sizing.suggest(snap, {"symbol": to, "entry": plan["limit"], "stop": plan["stop"],
                                            "conviction": h.get("confidence"), "reviewed": True,
                                            "sector": (self.profiles.get(to) or {}).get("sector")},
                                     regime=regime, sectors=sectors, today=today)
                if not sug.get("shares"):
                    why = f"{to} doesn't fit the account's rules ({sug.get('why_zero') or 'size is zero'})"
                else:
                    pull = bool(plan.get("is_pullback"))
                    params = {"symbol": to, "qty": int(sug["shares"]), "limit": plan["limit"], "stop": plan["stop"],
                              "target": plan["target"], "entry": "wait" if pull else "day"}
                    if pull:
                        params["expires"] = toppick._business_days_ahead(today, 5).isoformat()
                    ctx = self.trade_context(to)
                    pv = trading.preview(self.alpaca, params, ctx)
                    bad = [e for e in pv["errors"] if "buying power" not in e] + \
                          [w for w in pv["warnings"] if any(b in w for b in self.AUTO_BLOCK)]
                    if bad:
                        why = f"buying {to} would break a rule: {bad[0]}"
            if why:
                out[sym] = "not done: " + why
                trading.log_event("auto_swap_skipped", sym, {"to": to}, result=why)
                alerts.send(f"Swap idea not carried out: {sym} -> {to}",
                            f"Claude suggested it ({h.get('reason', '')}), but it was skipped: {why}. "
                            f"{sym} is still held.", priority="low", tags=["arrows_counterclockwise"])
                continue
            # 1) sell the holding
            trading.sell_now(self.alpaca, sym)
            trading.log_event("swap_sell", sym, {"to": to}, result=f"automatic swap into {to}")
            sold = False
            for _ in range(20):
                if not any(p["symbol"] == sym for p in self.alpaca.positions()):
                    sold = True
                    break
                time.sleep(1)
            done_today.append(sym)
            self.meta.setdefault("auto_swaps", {})[today.isoformat()] = done_today
            self._save_json("meta.json", self.meta)
            if not sold:
                out[sym] = f"sold {sym} (fill pending); {to} not bought yet: the next morning review can pick it up"
                alerts.send(f"Swap half done: {sym}", f"The sell order for {sym} didn't fill within 20 seconds, "
                            f"so {to} was not bought. The cash will be invested by the next review.",
                            tags=["warning"])
                continue
            # 2) buy the replacement (pullback entries are armed like any other)
            ctx = self.trade_context(to)
            if params["entry"] == "wait" and config.ARM_ORDERS and not self._near_limit(to, params["limit"]):
                trading.arm(params, f"swap from {sym}")
                how = f"pullback order for {to} at {alerts.money(params['limit'])} (armed, good through {params['expires']})"
            else:
                trading.place(self.alpaca, params, ctx)
                how = f"buy order for {params['qty']} {to} at {alerts.money(params['limit'])}"
            exits.remember_plan(to, ctx)
            trading.log_event("auto_swap", sym, {"to": to, **params}, result=how)
            out[sym] = f"done: sold {sym}, placed {how}"
            alerts.send(f"Swapped: {sym} -> {to}",
                        f"Sold {sym} and placed a {how}, stop {alerts.money(params['stop'])}, target "
                        f"{alerts.money(params['target'])}. Why: {h.get('reason', '')}", tags=["arrows_counterclockwise"])
        return out

    def _swap_blocker(self, h, plan):
        if not h.get("candidate_reviewed"):
            return f"{h['swap_to']} hasn't been news-reviewed by Claude yet"
        if not (plan.get("limit") and plan.get("stop") and plan.get("target")) or plan["stop"] >= plan["limit"]:
            return f"{h['swap_to']} has no complete buy plan (price, stop and target)"
        rr = (plan["target"] - plan["limit"]) / (plan["limit"] - plan["stop"])
        if rr < config.MIN_REWARD_RISK:
            return f"{h['swap_to']}'s reward:risk at the buy price is {rr:.1f}:1, under the {config.MIN_REWARD_RISK:g}:1 rule"
        return None

    def watch_fills(self):
        fills, new, meta = scorecard.sync_fills(self.alpaca)
        start = self.meta.get("fills_alert_from")
        if not start:                      # first run: don't alert about old fills
            self.meta["fills_alert_from"] = iso(now_utc())
            self._save_json("meta.json", self.meta)
            return
        events = list(reversed(trading.read_log(300)))
        for f in new:
            if config.CORE_ENABLED and f["symbol"] == config.CORE_ETF:
                continue                     # idle cash moving in/out of the core fund: no alert
            if parse_ts(f["transaction_time"]) < parse_ts(start):
                continue
            if f.get("type") == "partial_fill":
                continue
            reason = scorecard.sell_reason(f, meta, events) if f["side"] == "sell" else None
            label = {"Stop": "Stop hit", "Target": "Target hit", "AI sold": "AI sold", "Swap": "Swap sell",
                     "You sold": "Sold", "Sold": "Sold"}.get(reason)
            title, body, tags, email, prio = alerts.describe_fill(f, meta.get(f["order_id"]), label)
            alerts.send(title, body, priority=prio, tags=tags, email=email)

    def _at_official_close(self, positions):
        """Positions priced at today's official close (the daily bar), not Alpaca's latest price, which
        after 4pm ET can be a thin after-hours trade. A watch trigger like 'a close below $X' must use
        the real close."""
        try:
            snaps = self.alpaca.snapshots([p["symbol"] for p in positions]) or {}
        except Exception as e:
            log.info("official close: %s", e)
            snaps = {}
        out = []
        for p in positions:
            c = ((snaps.get(p["symbol"]) or {}).get("dailyBar") or {}).get("c")
            out.append(dict(p, price=float(c)) if c else p)
        return out

    def price_now(self, sym):
        f = self.feat_cache.get(sym) or self.features_for(sym)
        return f["price"] if f else None

    def spy_closes(self, start):
        c = self.meta.get("spy_base") or {}
        if c.get("start") != start:
            d0 = dt.date.fromisoformat(start)
            bars = self.alpaca.daily_bars(["SPY"], dt.datetime.combine(d0 - dt.timedelta(days=10), dt.time(), UTC),
                                          now_utc() - dt.timedelta(minutes=16)).get("SPY") or []
            before = [b for b in bars if b["t"][:10] < start]
            base = (before[-1] if before else (bars[0] if bars else {})).get("c")
            c = {"start": start, "base": base}
            self.meta["spy_base"] = c
            self._save_json("meta.json", self.meta)
        spy = self.state.get("spy") or {}
        return c.get("base"), spy.get("price")

    def scorecard(self):
        now = time.time()
        if getattr(self, "_sc_cache", None) and now - self._sc_cache[0] < 120:
            return self._sc_cache[1]
        sc = scorecard.build(self.alpaca, self.spy_closes, self.price_now, bench_fn=self.bench_closes)
        try:
            sc["track"] = tracker.summary()
        except Exception as e:
            log.warning("track record summary: %s", e)
        self._sc_cache = (now, sc)
        return sc

    def _snapshot(self, sym, deep=False):
        """The stock's numbers at the moment of the call, saved with it so winners and losers can be
        compared later on what was known beforehand (no hindsight). Uses cached data; deep=True (the
        few daily review calls) also fetches the latest earnings surprise and insider activity."""
        out = {}
        f = self.feat_cache.get(sym) or {}
        def put(k, v, nd=4):
            try:
                v = float(v)
                if v == v:                      # skip NaN
                    out[k] = round(v, nd)
            except (TypeError, ValueError):
                pass
        for k in ("rsi", "atr_pct", "r1w", "r1m", "r3m", "r6m", "rel3m", "off_high", "updown", "vol_ratio", "day_chg"):
            put(k, f.get(k))
        price = f.get("price")
        for k in ("sma20", "sma50", "sma200"):
            if price and f.get(k):
                put("vs_" + k, price / f[k] - 1)
        row = next((r for r in self.scored_rows if r["symbol"] == sym), None)
        if row:
            put("score", row.get("score"), 1)
            put("rank", self.scored_rows.index(row) + 1, 0)
        prof = self.profiles.get(sym) or {}
        if prof.get("sector"):
            out["sector"] = prof["sector"]
        put("mcap_musd", prof.get("mcap"), 0)
        m = (self.enrich_cache.get(sym) or {}).get("metrics") or {}
        for k in ("beta", "peTTM", "psTTM", "revenueGrowthQuarterlyYoy", "epsGrowthQuarterlyYoy",
                  "epsGrowthTTMYoy", "netProfitMarginTTM", "roeTTM"):
            put(k, m.get(k))
        rec = (self.enrich_cache.get(sym) or {}).get("recommendation") or {}
        n_an = sum(rec.get(k) or 0 for k in ("strongBuy", "buy", "hold", "sell", "strongSell"))
        if n_an:
            put("analyst_buy_share", ((rec.get("strongBuy") or 0) + (rec.get("buy") or 0)) / n_an, 3)
        e = self.earnings.get(sym)
        try:
            ed = dt.date.fromisoformat(str((e or {}).get("date") if isinstance(e, dict) else e)[:10])
            put("days_to_earnings", (ed - dt.datetime.now(ET).date()).days, 0)
        except (TypeError, ValueError):
            pass
        if deep:
            try:
                sp = [x for x in self.finnhub.earnings_surprises(sym) if x.get("surprisePercent") is not None]
                if sp:
                    put("eps_surprise_pct", sp[0]["surprisePercent"], 2)
                    out["eps_beats_of_4"] = sum(1 for x in sp[:4] if x["surprisePercent"] > 0)
            except Exception as ex:
                log.info("snapshot surprises %s: %s", sym, ex)
            try:
                tx = self.finnhub.insider_transactions(sym)
                out["insider_buys_90d"] = sum(1 for t in tx if t.get("transactionCode") == "P")
                out["insider_sells_90d"] = sum(1 for t in tx if t.get("transactionCode") == "S")
            except Exception as ex:
                log.info("snapshot insiders %s: %s", sym, ex)
        return out

    def _track(self, entries):
        """Log recommendations for the AI track record. Never lets a problem here stop the caller."""
        try:
            for e in entries:
                if e.get("kind") and "features" not in e:
                    try:
                        e["features"] = self._snapshot(e["symbol"], deep=e["kind"] in ("buy_now", "wait", "skip"))
                    except Exception as ex:
                        log.info("snapshot %s: %s", e.get("symbol"), ex)
            tracker.record([e for e in entries if e.get("kind")], today=dt.datetime.now(ET).date(),
                           spy_price=(self.state.get("spy") or {}).get("price"),
                           regime=(self.state.get("regime") or {}).get("level"))
        except Exception as e:
            log.warning("track record: %s", e)

    def daily_summary(self, canceled):
        sc = self.scorecard()
        pf = trading.portfolio(self.alpaca)
        a = pf["account"]
        lines = [f"Equity {alerts.money(a['equity'])} ({'+' if a['day_pl'] >= 0 else '-'}{alerts.money(abs(a['day_pl']))} today)."]
        vs = sc.get("vs_spy")
        if vs:
            lines.append(f"Since {vs['start']}: account {vs['account_return']*100:+.1f}% vs S&P 500 {vs['spy_return']*100:+.1f}%"
                         f" ({vs['difference']*100:+.1f} pts).")
        if pf["positions"]:
            lines.append("Positions:")
            for p in pf["positions"]:
                st = (p.get("stop") or {}).get("price")
                tg = (p.get("target") or {}).get("price")
                lines.append(f"  {p['symbol']}: {p['qty']:g} @ {alerts.money(p['avg'])}, now {alerts.money(p['price'])} "
                             f"({p['pl_pct']*100:+.1f}%), stop {alerts.money(st) if st else 'none'}, "
                             f"target {alerts.money(tg) if tg else 'none'}")
        today = dt.datetime.now(ET).date().isoformat()
        acts = [e for e in trading.read_log(100) if parse_ts(e["at"]).astimezone(ET).date().isoformat() == today
                and e["action"] in ("buy", "sell_now", "auto_exit", "ai_exit", "swap_sell", "edit_exits")]
        if acts:
            lines.append("Today's activity:")
            for e in reversed(acts):
                lines.append(f"  {e['action'].replace('_', ' ')} {e.get('symbol') or ''}: "
                             f"{e.get('error') or (e['result'] if isinstance(e.get('result'), str) else 'ok')}"[:160])
        if canceled:
            lines.append("Unfilled today-only buys canceled: " + ", ".join(canceled))
        st = sc.get("stats") or {}
        if st.get("count"):
            lines.append(f"Closed trades: {st['count']}, win rate {st['win_rate']*100:.0f}%, "
                         f"realized {alerts.money(st['total_pnl'])}.")
        rg = self.state.get("regime")
        if rg:
            lines.append(f"{rg['label']}.")
        alerts.send("Stock Scout daily summary", "\n".join(lines), tags=["bar_chart"], email=True)

    def trade_context(self, symbol):
        ctx = self._trade_context(symbol)
        ctx["regime"] = self.state.get("regime")
        try:
            ctx["atr"] = (self.features_for(symbol) or {}).get("atr")
        except Exception:
            ctx["atr"] = None
        return ctx

    def _holdings_brief(self, pf):
        """What the account already owns, for the morning review's portfolio view."""
        recs = exits.load()
        out = []
        for p in pf.get("positions") or []:
            sym = p["symbol"]
            f = self.feat_cache.get(sym) or {}
            prof = self.profiles.get(sym) or {}
            first = (recs.get(sym) or {}).get("first_seen")
            out.append({"symbol": sym, "industry": prof.get("sector"),
                        "value": round(p["qty"] * p["price"], 2), "pl_pct": p.get("pl_pct"),
                        "return_1m": f.get("r1m"), "return_3m": f.get("r3m"),
                        "days_held": (dt.date.today() - dt.date.fromisoformat(first)).days if first else None})
        return out

    def _trade_context(self, symbol):
        """Plan + earnings for a symbol from the current picks, for order warnings."""
        st = self.get_state()
        tp = st.get("top_pick") or {}
        if tp.get("symbol") == symbol and tp.get("plan") and tp.get("decision") == "buy":
            return {"plan": tp["plan"], "thesis": tp.get("why_now"), "horizon": tp.get("horizon"),
                    "source": "top pick", "conviction": tp.get("conviction"), "top_pick": True,
                    "sector": tp.get("sector"), "reviewed": True,
                    "earnings": next((p.get("earnings") for p in st.get("picks", [])
                                      if p["symbol"] == symbol), self.earnings.get(symbol))}
        for p in st.get("picks", []):
            if p["symbol"] == symbol:
                return {"plan": p.get("plan"), "earnings": p.get("earnings"), "thesis": p.get("thesis"),
                        "horizon": p.get("horizon"), "source": "top 10", "conviction": p.get("conviction"),
                        "sector": p.get("sector"), "reviewed": True}
        return {"earnings": self.earnings.get(symbol), "reviewed": False,
                "sector": (self.profiles.get(symbol) or {}).get("sector")}

    # ------------------------------------------------------------ main loop
    def _minutes_since(self, key):
        t = parse_ts(self.meta.get(key))
        return (now_utc() - t).total_seconds() / 60 if t else 1e9

    def tick(self):
        self.clock = self.alpaca.clock()
        is_open = bool(self.clock.get("is_open"))
        self._status(market_open=is_open, next_open=self.clock.get("next_open"),
                     next_close=self.clock.get("next_close"), checked_at=iso(now_utc()),
                     scan_minutes=config.SCAN_MINUTES, arm_pct=config.ARM_PCT,
                     armed_missed=(self.meta.get("armed_missed") or [])[-20:],
                     armed_sent=len(self.meta.get("armed_sent") or []), ai_minutes=config.AI_REFRESH_MINUTES,
                     ai_enabled=bool(config.ANTHROPIC_API_KEY),
                     top_pick_times=config.TOP_PICK_TIMES_ET, top_pick_model=config.review_model(),
                     web_search=config.TOP_PICK_WEB_SEARCH, reviews_max=config.TOP_PICK_MAX_PER_DAY,
                     reviews_today=(self.meta.get("top_pick_runs") or {}).get(
                         dt.datetime.now(ET).date().isoformat(), 0))

        if config.TRADING_ENABLED and config.ALPACA_KEY_ID:
            try:
                self.trading_housekeeping(is_open)
            except Exception as e:
                self._error("order cleanup", e)

        if not self.universe or self._minutes_since("universe_at") > 24 * 60 * 3:
            self.build_universe()

        now_et = dt.datetime.now(ET)
        after_close = now_et.hour * 60 + now_et.minute >= 16 * 60 + 20
        hist_age = self._minutes_since("history_at")
        hist_at_et = parse_ts(self.meta["history_at"]).astimezone(ET) if self.meta.get("history_at") else None
        stale_after_close = (not is_open and after_close and now_et.weekday() < 5 and
                             (hist_at_et is None or hist_at_et.date() < now_et.date() or
                              hist_at_et.hour * 60 + hist_at_et.minute < 16 * 60 + 20))
        if not self.history or hist_age > 18 * 60 or stale_after_close:
            self.refresh_history(is_open)
            self.meta["post_close_done"] = False

        missing_etfs = [e for e in toppick.SECTOR_ETFS if e not in self.history]
        if self.history and missing_etfs and not getattr(self, "_etf_backfilled", False):
            self._etf_backfilled = True  # one try per process start
            try:
                end = now_utc() - dt.timedelta(minutes=16)
                if is_open:
                    end = dt.datetime.combine(now_et.date(), dt.time(0, 0), ET).astimezone(UTC)
                for s, b in self.alpaca.daily_bars(missing_etfs, end - dt.timedelta(days=400), end).items():
                    if len(b) >= 130:
                        self.history[s] = {"c": np.array([x["c"] for x in b], float),
                                           "h": np.array([x["h"] for x in b], float),
                                           "l": np.array([x["l"] for x in b], float),
                                           "v": np.array([x["v"] for x in b], float),
                                           "last_date": b[-1]["t"][:10]}
                self._save_pickle("history.pkl", self.history)
            except Exception as e:
                self._error("sector ETF history", e)

        if self.earnings_at is None or (now_utc() - self.earnings_at).total_seconds() > 6 * 3600:
            self.refresh_earnings()

        self.fetch_profiles(budget_seconds=40 if self.shortlist else 50)

        warming_up = (self.state["status"].get("profiles_pending") or 0) > 50
        scan_due = (is_open and self._minutes_since("last_scan") >= config.SCAN_MINUTES) or \
                   (not is_open and not self.meta.get("post_close_done")) or not self.shortlist or \
                   (warming_up and self._minutes_since("last_scan") >= 10)
        if scan_due:
            self.scan()
            if not is_open:
                self.meta["post_close_done"] = True
                self.meta["post_close_ai_due"] = config.AI_AFTER_CLOSE
            self._save_json("meta.json", self.meta)

        if config.TRADING_ENABLED and config.EXIT_MANAGER_ENABLED and config.ALPACA_KEY_ID and self.history:
            try:
                self.manage_exits(is_open)
            except Exception as e:
                self._error("exit manager", e)
            try:
                # after a restart on a market day: place today's approved orders that were skipped earlier
                if is_open and not getattr(self, "_auto_retry_done", False):
                    self._auto_retry_done = True
                    rv = self.state.get("plan_review") or {}
                    today_s = now_utc().astimezone(ET).date().isoformat()
                    if rv.get("date") == today_s:
                        self.auto_place(today_s)
            except Exception as e:
                self._error("automatic buy orders", e)
            try:
                if self._minutes_since("last_armed_check") >= config.SCAN_MINUTES:
                    self.meta["last_armed_check"] = iso(now_utc())
                    self.manage_armed(is_open)
            except Exception as e:
                self._error("pullback orders", e)
            try:
                self.rebalance_core(is_open)
            except Exception as e:
                self._error("core fund", e)

        if config.ANTHROPIC_API_KEY and self.shortlist and (not warming_up or self.force_ai):
            ai_due = self.force_ai or self.state.get("picks_source") != "ai" or \
                     (is_open and self._minutes_since("last_ai_attempt") >= config.AI_REFRESH_MINUTES) or \
                     (not is_open and self.meta.get("post_close_ai_due"))
            if ai_due and not self.force_ai and self.state.get("picks_source") == "ai" and is_open and \
                    self._ai_ran_today() and self._nothing_fits():
                ai_due = False          # account full: one AI top 10 a day is enough (saves cost)
            if ai_due and not self.force_ai and config.AI_DAILY_ONLY and self.state.get("picks_source") == "ai":
                ai_due = False          # written once a day, just before the morning review
            if ai_due and self._minutes_since("last_ai_attempt") >= 5:
                self.force_ai = False
                self.meta["post_close_ai_due"] = False
                try:
                    self.run_ai()
                except Exception as e:
                    self._error("AI write-ups", e)

        slot = self.top_pick_due(is_open) if config.ANTHROPIC_API_KEY and not warming_up else None
        if slot and self.state.get("picks"):
            self.force_top_pick = False
            today = dt.datetime.now(ET).date().isoformat()
            slots = self.meta.get("top_pick_slots", {})
            slots = {today: slots.get(today, []) + ([slot] if slot != "manual" else [])}
            # a missed slot (e.g. app restarted late) counts as done once anything runs
            now_et = dt.datetime.now(ET)
            for sl in config.TOP_PICK_TIMES_ET:
                hh, mm = (int(x) for x in sl.split(":"))
                if now_et.hour * 60 + now_et.minute >= hh * 60 + mm and sl not in slots[today]:
                    slots[today].append(sl)
            self.meta["top_pick_slots"] = slots
            self._save_json("meta.json", self.meta)
            if slot != "manual" and self._minutes_since("last_ai") > 120 and self._top10_worth_refreshing():
                try:
                    self.run_ai()  # make sure the pick is chosen from a fresh top 10
                except Exception as e:
                    self._error("AI write-ups", e)
            try:
                self.run_top_pick(slot)
            except Exception as e:
                self._error("Buy plan review", e)
                self._status(top_pick_note=f"Last review attempt failed: {str(e)[:160]}", top_pick_note_at=iso(now_utc()))

    def run_forever(self):
        log.info("engine starting")
        while True:
            try:
                self.tick()
            except Exception as e:
                self._error("update loop", e)
                time.sleep(60)
            time.sleep(30)

    def start(self):
        threading.Thread(target=self.run_forever, daemon=True, name="engine").start()
