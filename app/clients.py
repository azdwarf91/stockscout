"""Thin API clients for Alpaca (market data), Finnhub (fundamentals/news) and Anthropic."""
import json
import re
import datetime as dt
import logging
import threading
import time

import requests

from . import config

log = logging.getLogger("clients")


class RateLimiter:
    """Simple sliding-window limiter: at most `per_minute` calls in any 60s."""

    def __init__(self, per_minute):
        self.per_minute = per_minute
        self.calls = []
        self.lock = threading.Lock()

    def wait(self):
        with self.lock:
            while True:
                now = time.time()
                self.calls = [t for t in self.calls if now - t < 60]
                if len(self.calls) < self.per_minute:
                    self.calls.append(now)
                    return
                time.sleep(60 - (now - self.calls[0]) + 0.05)


_session = requests.Session()


def _get(url, params=None, headers=None, limiter=None, tries=4, timeout=30):
    for attempt in range(tries):
        if limiter:
            limiter.wait()
        try:
            r = _session.get(url, params=params, headers=headers, timeout=timeout)
        except requests.RequestException as e:
            log.warning("GET %s failed (%s), retrying", url, e)
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            log.warning("GET %s -> %s, backing off", url, r.status_code)
            time.sleep(5 * (attempt + 1))
            continue
        return r
    raise RuntimeError(f"GET {url} failed after {tries} tries")


# ---------------------------------------------------------------- Alpaca
class Alpaca:
    def __init__(self):
        self.h = {"APCA-API-KEY-ID": config.ALPACA_KEY_ID,
                  "APCA-API-SECRET-KEY": config.ALPACA_SECRET_KEY}
        self.limiter = RateLimiter(170)  # free plan allows 200/min
        self.snapshot_feed = "delayed_sip"

    def clock(self):
        r = _get(f"{config.ALPACA_TRADING_URL}/v2/clock", headers=self.h, limiter=self.limiter)
        r.raise_for_status()
        return r.json()

    def assets(self):
        r = _get(f"{config.ALPACA_TRADING_URL}/v2/assets",
                 params={"status": "active", "asset_class": "us_equity"},
                 headers=self.h, limiter=self.limiter, timeout=120)
        r.raise_for_status()
        return r.json()

    def daily_bars(self, symbols, start, end):
        """Split+dividend adjusted daily bars from the full consolidated (SIP) feed.
        `end` must be >15 minutes ago on the free plan."""
        out = {}
        params = {"symbols": ",".join(symbols), "timeframe": "1Day",
                  "start": start.isoformat(), "end": end.isoformat(),
                  "adjustment": "all", "feed": "sip", "limit": 10000}
        while True:
            r = _get(f"{config.ALPACA_DATA_URL}/v2/stocks/bars", params=params,
                     headers=self.h, limiter=self.limiter, timeout=120)
            if r.status_code != 200:
                log.error("bars error %s: %s", r.status_code, r.text[:300])
                r.raise_for_status()
            j = r.json()
            for sym, bars in (j.get("bars") or {}).items():
                out.setdefault(sym, []).extend(bars)
            tok = j.get("next_page_token")
            if not tok:
                return out
            params["page_token"] = tok

    def snapshots(self, symbols):
        """Latest trade + today's daily bar. Uses 15-min delayed full-market data
        (free), falling back to IEX-only if that feed is refused."""
        params = {"symbols": ",".join(symbols), "feed": self.snapshot_feed}
        r = _get(f"{config.ALPACA_DATA_URL}/v2/stocks/snapshots", params=params,
                 headers=self.h, limiter=self.limiter, timeout=60)
        if r.status_code == 403 and self.snapshot_feed != "iex":
            log.warning("delayed_sip refused, falling back to IEX for snapshots")
            self.snapshot_feed = "iex"
            return self.snapshots(symbols)
        r.raise_for_status()
        j = r.json()
        return j.get("snapshots", j)

    def news(self, symbols, days=7, limit=50, content=False):
        start = (dt.datetime.utcnow() - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        r = _get(f"{config.ALPACA_DATA_URL}/v1beta1/news",
                 params={"symbols": ",".join(symbols), "start": start, "limit": limit,
                         "sort": "desc", "include_content": str(content).lower(),
                         "exclude_contentless": str(content).lower()},
                 headers=self.h, limiter=self.limiter)
        if r.status_code != 200:
            return []
        return r.json().get("news", [])


    # ---- trading (paper or live, depending on ALPACA_TRADING_URL) ----
    def _send(self, method, path, body=None, params=None):
        url = f"{config.ALPACA_TRADING_URL}{path}"
        self.limiter.wait()
        r = _session.request(method, url, json=body, params=params, headers=self.h, timeout=30)
        if r.status_code >= 400:
            try:
                msg = r.json().get("message") or r.text
            except ValueError:
                msg = r.text
            raise BrokerError(f"Alpaca: {msg}", r.status_code)
        if r.status_code == 204 or not r.content:
            return None
        return r.json()

    def account(self):
        return self._send("GET", "/v2/account")

    def positions(self):
        return self._send("GET", "/v2/positions")

    def open_orders(self):
        """All working orders, including bracket stop legs that Alpaca keeps 'held'
        (those are left out of status=open, so we read them from the parent orders)."""
        flat = self._send("GET", "/v2/orders", params={"status": "open", "nested": "false", "limit": 500})
        after = (dt.datetime.utcnow() - dt.timedelta(days=95)).strftime("%Y-%m-%dT%H:%M:%SZ")
        nested = self._send("GET", "/v2/orders", params={"status": "all", "nested": "true", "limit": 500,
                                                          "after": after, "direction": "desc"})
        return merge_open_orders(flat, nested)

    def recent_orders(self, limit=30):
        return self._send("GET", "/v2/orders", params={"status": "all", "nested": "true", "limit": limit,
                                                        "direction": "desc"})

    def fills(self, after_iso):
        """Completed fills after a time, oldest first."""
        out, token = [], None
        for _ in range(10):
            params = {"after": after_iso, "direction": "asc", "page_size": 100}
            if token:
                params["page_token"] = token
            page = self._send("GET", "/v2/account/activities/FILL", params=params) or []
            out.extend(page)
            if len(page) < 100:
                break
            token = page[-1]["id"]
        return out

    def portfolio_history(self, start_date):
        return self._send("GET", "/v2/account/portfolio/history",
                          params={"date_start": start_date, "timeframe": "1D", "intraday_reporting": "market_hours"})

    def get_order(self, order_id):
        return self._send("GET", f"/v2/orders/{order_id}", params={"nested": "true"})

    def asset(self, symbol):
        return self._send("GET", f"/v2/assets/{symbol}")

    def submit_order(self, body):
        return self._send("POST", "/v2/orders", body=body)

    def replace_order(self, order_id, body):
        return self._send("PATCH", f"/v2/orders/{order_id}", body=body)

    def cancel_order(self, order_id):
        return self._send("DELETE", f"/v2/orders/{order_id}")

    def close_position(self, symbol):
        return self._send("DELETE", f"/v2/positions/{symbol}")

    def live_quote(self, symbol):
        """Real-time IEX quote (free). Single exchange, so treat it as a close guide."""
        r = _get(f"{config.ALPACA_DATA_URL}/v2/stocks/{symbol}/snapshot", params={"feed": "iex"},
                 headers=self.h, limiter=self.limiter)
        if r.status_code != 200:
            raise BrokerError(f"No live quote for {symbol} ({r.status_code})", r.status_code)
        j = r.json()
        q, t, d = j.get("latestQuote") or {}, j.get("latestTrade") or {}, j.get("prevDailyBar") or {}
        return {"bid": q.get("bp"), "ask": q.get("ap"), "last": t.get("p"),
                "quote_time": q.get("t"), "trade_time": t.get("t"), "prev_close": d.get("c")}


OPEN_STATUSES = {"new", "accepted", "held", "partially_filled", "pending_new", "accepted_for_bidding",
                 "pending_replace", "calculated"}


def merge_open_orders(flat, nested):
    out = {o["id"]: o for o in (flat or [])}
    for parent in nested or []:
        for o in [parent] + list(parent.get("legs") or []):
            if o.get("status") in OPEN_STATUSES and o["id"] not in out:
                out[o["id"]] = o
    return list(out.values())


class BrokerError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


# ---------------------------------------------------------------- Finnhub
class Finnhub:
    def __init__(self):
        self.limiter = RateLimiter(55)  # free plan allows 60/min

    def _call(self, path, **params):
        if not config.FINNHUB_API_KEY:
            return None
        params["token"] = config.FINNHUB_API_KEY
        try:
            r = _get(f"{config.FINNHUB_URL}{path}", params=params, limiter=self.limiter)
        except RuntimeError as e:
            log.warning("finnhub %s: %s", path, e)
            return None
        if r.status_code != 200:
            log.info("finnhub %s %s -> %s", path, params.get("symbol", ""), r.status_code)
            return None
        try:
            return r.json()
        except ValueError:
            return None

    def symbols(self):
        return self._call("/stock/symbol", exchange="US") or []

    def profile(self, symbol):
        return self._call("/stock/profile2", symbol=symbol)

    def metrics(self, symbol):
        j = self._call("/stock/metric", symbol=symbol, metric="all")
        return (j or {}).get("metric") or {}

    def recommendation(self, symbol):
        j = self._call("/stock/recommendation", symbol=symbol)
        return j[0] if isinstance(j, list) and j else None

    def company_news(self, symbol, days=7):
        to = dt.date.today()
        fr = to - dt.timedelta(days=days)
        j = self._call("/company-news", symbol=symbol, **{"from": fr.isoformat(), "to": to.isoformat()})
        return j if isinstance(j, list) else []

    def earnings_surprises(self, symbol):
        j = self._call("/stock/earnings", symbol=symbol)
        return j if isinstance(j, list) else []

    def insider_transactions(self, symbol, days=90):
        fr = (dt.date.today() - dt.timedelta(days=days)).isoformat()
        j = self._call("/stock/insider-transactions", symbol=symbol, **{"from": fr})
        return (j or {}).get("data") or []

    def earnings_calendar(self, days_ahead=30, symbol=None):
        fr = dt.date.today()
        to = fr + dt.timedelta(days=days_ahead)
        params = {"from": fr.isoformat(), "to": to.isoformat()}
        if symbol:
            params["symbol"] = symbol
        j = self._call("/calendar/earnings", **params)
        return (j or {}).get("earningsCalendar") or []


# ---------------------------------------------------------------- SEC EDGAR
class SEC:
    """Recent filings (8-K etc.) straight from the SEC. Free; SEC asks for <=10 req/sec
    and a User-Agent with contact info."""

    def __init__(self):
        self.h = {"User-Agent": config.SEC_USER_AGENT, "Accept-Encoding": "gzip, deflate"}
        self.limiter = RateLimiter(300)
        self.cik = {}

    def _load_ciks(self):
        r = _get("https://www.sec.gov/files/company_tickers.json", headers=self.h,
                 limiter=self.limiter, tries=2)
        if r.status_code == 200:
            self.cik = {v["ticker"].upper(): int(v["cik_str"]) for v in r.json().values()}

    def recent_filings(self, symbol, days=45, forms=("8-K", "10-Q", "10-K", "S-1", "S-3", "424B5", "SC 13D", "4")):
        try:
            if not self.cik:
                self._load_ciks()
            cik = self.cik.get(symbol.upper().replace(".", "-"))
            if not cik:
                return []
            r = _get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", headers=self.h,
                     limiter=self.limiter, tries=2)
            if r.status_code != 200:
                return []
            rec = r.json().get("filings", {}).get("recent", {})
        except Exception as e:
            log.info("sec %s: %s", symbol, e)
            return []
        cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
        out = []
        for form, date, desc, items in zip(rec.get("form", []), rec.get("filingDate", []),
                                           rec.get("primaryDocDescription", []),
                                           rec.get("items", [""] * len(rec.get("form", [])))):
            if date < cutoff:
                break
            if form in forms and form != "4":
                out.append({"form": form, "date": date, "desc": desc, "items": items})
        return out[:10]


# ---------------------------------------------------------------- Anthropic
def claude(system, user, max_tokens=6000, model=None, tools=None, return_meta=False):
    """Call the Messages API. Handles server-side tool pauses (web search).
    Returns (text, usage) or, with return_meta, (text, usage, meta) where meta has
    citations and search queries."""
    messages = [{"role": "user", "content": user}]
    usage, blocks = {}, []
    for _ in range(4):
        body = {"model": model or config.ANTHROPIC_MODEL, "max_tokens": max_tokens,
                "system": system, "messages": messages}
        if tools:
            body["tools"] = tools
        r = requests.post(
            config.ANTHROPIC_URL,
            headers={"x-api-key": config.ANTHROPIC_API_KEY,
                     "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json=body, timeout=600)
        if r.status_code != 200:
            raise RuntimeError(f"Anthropic API {r.status_code}: {r.text[:500]}")
        j = r.json()
        for k, v in (j.get("usage") or {}).items():
            if isinstance(v, (int, float)):
                usage[k] = usage.get(k, 0) + v
            elif isinstance(v, dict):  # e.g. server_tool_use: {web_search_requests: n}
                d = usage.setdefault(k, {})
                for kk, vv in v.items():
                    if isinstance(vv, (int, float)):
                        d[kk] = d.get(kk, 0) + vv
        content = j.get("content", [])
        blocks.extend(content)
        if j.get("stop_reason") == "max_tokens":
            log.warning("model reply hit the %d-token limit and was cut off", max_tokens)
        if j.get("stop_reason") != "pause_turn":
            break
        messages = messages + [{"role": "assistant", "content": content}]
    from . import costs
    costs.add(body["model"], usage)
    # text after the last tool block is the final answer
    last_tool = max([i for i, b in enumerate(blocks) if b.get("type") != "text"], default=-1)
    final = "".join(b.get("text", "") for b in blocks[last_tool + 1:] if b.get("type") == "text")
    if not final.strip():
        final = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    if not return_meta:
        return final, usage
    cites, seen = [], set()
    for b in blocks:
        for c in b.get("citations") or []:
            if c.get("url") and c["url"] not in seen:
                seen.add(c["url"])
                cites.append({"url": c["url"], "title": c.get("title")})
    queries = [b.get("input", {}).get("query") for b in blocks if b.get("type") == "server_tool_use"]
    return final, usage, {"citations": cites, "queries": [q for q in queries if q]}



FIX_JSON_SYSTEM = ("You repair broken JSON. Return ONLY the same data as one valid JSON object: escape quotes "
                   "inside strings, add missing commas or brackets, change nothing else.")


def parse_json(text, runner=None, model=None, max_tokens=8000, require=None):
    """The JSON object in a model reply. Long replies sometimes contain a stray quote or a missing comma,
    or are cut off; if the reply doesn't parse, ask the model once to repair it (only then does it cost
    a call). require = the top-level key the caller needs (e.g. "picks"): a result without it is treated
    as a failure, so a cut-off reply can't pass off one inner object as the whole answer."""
    def extract(t):
        d = _extract(t)
        if require and (not isinstance(d, dict) or require not in d):
            raise ValueError(f"reply has no '{require}'")
        return d

    def _extract(t):
        t = (t or "").strip()
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            raise ValueError("no JSON in model output")
        s = m.group(0)
        try:
            return json.loads(s)
        except ValueError as first:
            for i in [k for k, ch in enumerate(s) if ch == "{"][1:]:
                try:
                    d = json.loads(s[i:])
                except ValueError:
                    continue
                if not require or (isinstance(d, dict) and require in d):
                    return d
            raise first
    try:
        return extract(text)
    except ValueError as e:
        if not runner:
            raise
        log.warning("model reply was not valid JSON (%s); asking for a repair", e)
        out = runner(FIX_JSON_SYSTEM, text, max_tokens=max_tokens, model=model)
        fixed = out[0] if isinstance(out, tuple) else out
        return extract(fixed)
