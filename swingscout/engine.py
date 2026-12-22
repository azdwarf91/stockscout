#!/usr/bin/env python3
"""Swing Scout engine: four ways of looking for stocks with signs of a 50%+ move.

Version 1 Numbers   reason = big up day on heavy volume
Version 2 News      reason = a company announcement filed with the SEC or a new 5% investor, and no red flags
Version 3 Insiders  reason = executives or directors buying their own stock
Version 4 Quality   reason = profitable, margins rising, solid balance sheet, fair price for its sales
All four also need: sales growth speeding up, a breakout, strength, and safety.

It only reads data. It contains no code that can place an order.
Commands: setup | full | backtest | scan | nightly      (Python 3.9+, nothing to install)
"""
import array, bisect, collections, csv, datetime as dt, fcntl, getpass, gzip, html, io, json, os
import re, shutil, sqlite3, statistics as st, sys, time, zipfile
import http.client as http_client
import urllib.error, urllib.parse, urllib.request, zlib
import xml.etree.ElementTree as ET

HOME = os.environ.get("SWING_HOME", os.path.expanduser("~/swing_scout_data"))
CONFIG, DB = os.path.join(HOME, "config.json"), os.path.join(HOME, "data.db")
LOCK, SIGNALS = os.path.join(HOME, "job.lock"), os.path.join(HOME, "backtest_signals.csv")
START = "2016-01-01"
VERSIONS = {"1": "Numbers", "2": "News", "3": "Insiders", "4": "Quality"}

# ---- The rules. Chosen before seeing any results; avoid tuning them to fit. ----
R = dict(
    min_cap=300e6, max_cap=10e9,   # company size
    min_price=3.0, min_dollar_vol=2e6,  # tradeable (50-day average)
    min_qtr_sales=10e6,            # a real business
    min_growth=0.15,               # sales up 15%+ on a year ago, and speeding up
    max_filing_age=130,            # days since the latest results were filed
    jump=0.08, jump_vol=2.0, jump_days=60,  # big up day on heavy volume
    base_days=20, breakout_vol=1.5,  # new 52-week high after 20+ days without one
    beat_spy=0.10,                 # 6-month return beats SPY by 10 points
    max_dilution=0.10, min_runway=1.0,  # share growth; years of cash
    hold=126, cooldown=60,         # about 6 months; no repeat alert for 60 days
    news_days=90, trouble_days=30, # how far back news and red flags count (calendar days)
    insider_days=180, insider_total=100e3, insider_solo=250e3,
    min_equity=0.30, max_ps=5.0,   # Quality: owners' share of assets; company value / yearly sales
    trail=0.25, fail=0.07,         # exits: 25% off the peak; 7% below the breakout level
    win=0.50, loss=-0.30, cost=0.005,  # round-trip trading cost
)
SPLIT_DATE = "2022-01-01"          # rules must work both before and after this
COMMON = ["growth", "breakout", "strength", "safety"]
EPOCH = dt.date(1970, 1, 1)


def day(s): return (dt.date.fromisoformat(s[:10]) - EPOCH).days
def iso(d): return (EPOCH + dt.timedelta(days=int(d))).isoformat()
def today(): return (dt.date.today() - EPOCH).days


class Refused(Exception):
    """A data source turned us down in a way retrying will not fix."""


def market_day():
    """The latest day whose closing prices should be final."""
    return ((dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=21, minutes=20)).date() - EPOCH).days


# ---------------------------------------------------------------- downloads
_last = {}

def http(url, headers, gap, key, tries=6, data=None, to=None, limit=None):
    """GET with pacing, gzip and retries. Returns bytes, or None for a 404.
    With `to`, saves straight to that file so large downloads use almost no memory."""
    for n in range(tries):
        wait = _last.get(key, 0) + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        _last[key] = time.time()
        try:
            req = urllib.request.Request(url, data=data, headers={**headers, "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=90) as r:
                if to:
                    src = gzip.GzipFile(fileobj=r) if r.headers.get("Content-Encoding") == "gzip" else r
                    with open(to, "wb") as f:
                        shutil.copyfileobj(src, f, 1 << 16)
                    return b""
                if limit:                   # only the start of a large file
                    src = gzip.GzipFile(fileobj=r) if r.headers.get("Content-Encoding") == "gzip" else r
                    return src.read(limit)
                raw = r.read()
                return gzip.decompress(raw) if r.headers.get("Content-Encoding") == "gzip" else raw
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (401, 403) and key == "alpaca":
                raise Refused("Alpaca refused the request (%d). Check that the keys are right "
                              "and belong to the paper account." % e.code)
            if e.code in (400, 422):
                raise
            if n == tries - 1:
                raise
        except (urllib.error.URLError, OSError, EOFError, zlib.error, http_client.HTTPException):
            if n == tries - 1:
                raise
        time.sleep(min(60, 3 * 2 ** n))


def config():
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except FileNotFoundError:
        raise Refused("No keys saved yet. Run the installer again.")


def alpaca(url, cfg, **q):
    q = {k: v for k, v in q.items() if v is not None}
    h = {"APCA-API-KEY-ID": cfg["key"], "APCA-API-SECRET-KEY": cfg["secret"]}
    # 100 a minute: half the free limit, leaving room for anything else on the account
    return json.loads(http(url + "?" + urllib.parse.urlencode(q), h, 0.6, "alpaca"))


def sec(url, cfg, tries=6, to=None, limit=None):
    return http(url, {"User-Agent": "SwingScout personal research " + cfg["email"]}, 0.15, "sec", tries, to=to, limit=limit)


def db():
    os.makedirs(HOME, exist_ok=True)
    c = sqlite3.connect(DB, timeout=60)
    c.executescript("""
      pragma journal_mode=wal;
      create table if not exists stock(symbol text primary key, cik int, name text, active int);
      create table if not exists price(symbol text primary key, fetched int, data blob);
      create table if not exists facts(cik int primary key, fetched int, data blob);
      create table if not exists subs(cik int primary key, fetched int, data blob);
      create table if not exists news(symbol text, day int, data blob, primary key(symbol, day));
      create table if not exists quality(cik int primary key, fetched int, data blob);
      create table if not exists release(acc text primary key, data blob);
      create table if not exists insider(acc text, cik int, filed int, owner text, role text, value real);
      create index if not exists insider_cik on insider(cik, filed);
      create table if not exists seen4(acc text primary key);
      create table if not exists pick(version text, symbol text, day int, price real, primary key(version, symbol, day));
      create table if not exists meta(k text primary key, v text);""")
    return c


def put(c, k, v):
    c.execute("insert or replace into meta values(?,?)", (k, json.dumps(v))); c.commit()

def get(c, k, default=None):
    r = c.execute("select v from meta where k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default

_step = [0.0]
def step(c, text, force=True):
    """Progress shown on the site."""
    if force or time.time() - _step[0] > 3:
        _step[0] = time.time()
        put(c, "step", text)
        print(text, flush=True)


def pack(obj): return zlib.compress(json.dumps(obj, separators=(",", ":")).encode(), 6)
def unpack(b): return json.loads(zlib.decompress(b))

FIELDS = ("d", "o", "c", "v", "raw")   # open/close/volume split-adjusted; raw = actual close

def pack_bars(p):
    a = array.array("d")
    for f in FIELDS:
        a.extend(p[f])
    return zlib.compress(a.tobytes(), 3)

def unpack_bars(b):
    a = array.array("d"); a.frombytes(zlib.decompress(b))
    n = len(a) // len(FIELDS)
    p = {f: a[i * n:(i + 1) * n] for i, f in enumerate(FIELDS)}
    p["d"] = [int(x) for x in p["d"]]
    return p


NOISE = re.compile(r"\b(COMMON|STOCK|SHARES?|ORDINARY|CLASS [A-Z]|AMERICAN DEPOSITARY.*|ADS|ADR|"
                   r"INCORPORATED|INC|CORPORATION|CORP|COMPANY|CO|LIMITED|LTD|PLC|LLC|LP|HOLDINGS?|THE|"
                   r"NEW|PAR VALUE.*|DE|MD|NV|MA|DELAWARE)\b")
NOT_STOCK = re.compile(r"\b(WARRANTS?|RIGHTS?|UNITS?|PREFERRED|PFD|NOTES?|ETF|ETN|FUND|TRUST UNITS|DEBENTURES?|"
                       r"ACQUISITION CORP)\b", re.I)

def norm(name):
    s = re.sub(r"/[A-Z ]*/?", " ", name.upper())
    s = re.sub(r"[^A-Z0-9 ]", " ", s.replace("&", " AND ").replace("'", "").replace(".", ""))
    return " ".join(NOISE.sub(" ", s).split())


def fetch_list(c, cfg):
    step(c, "Getting the list of stocks")
    live = json.loads(sec("https://www.sec.gov/files/company_tickers.json", cfg))
    url = "https://paper-api.alpaca.markets/v2/assets"
    act = {a["symbol"]: a for a in alpaca(url, cfg, status="active", asset_class="us_equity")
           if a.get("exchange") in ("NYSE", "NASDAQ", "AMEX")}
    dead = alpaca(url, cfg, status="inactive", asset_class="us_equity")
    rows, used = [], set()
    for v in live.values():
        s, k = v["ticker"].replace("-", "."), int(v["cik_str"])
        if s in act and k not in used and not NOT_STOCK.search(act[s].get("name") or ""):
            used.add(k); rows.append((s, k, v["title"], 1))
    # Delisted companies are not in the SEC ticker list, so match them on name.
    want = collections.defaultdict(list)
    for a in dead:
        nm = a.get("name") or ""
        if a["symbol"] not in act and re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", a["symbol"]) \
                and nm and not NOT_STOCK.search(nm):
            n = norm(nm)
            if len(n) > 3:
                want[n].append(a["symbol"])
    hits = collections.defaultdict(set)
    tmp = os.path.join(HOME, "names.tmp")
    sec("https://www.sec.gov/Archives/edgar/cik-lookup-data.txt", cfg, to=tmp)
    if os.path.exists(tmp):
        with open(tmp, encoding="latin-1") as fh:
            for row in fh:
                m = re.match(r"(.+):(\d{10}):", row)
                if m:
                    n = norm(m[1])
                    if n in want:
                        hits[n].add(int(m[2]))
        os.remove(tmp)
    found = 0
    for n, syms in want.items():
        ids = hits.get(n, set())
        if len(ids) == 1 and not ids & used:
            used |= ids; found += 1
            rows.append((sorted(syms, key=len)[0], next(iter(ids)), n.title(), 0))
    c.execute("delete from stock")
    c.executemany("insert or replace into stock values(?,?,?,?)", rows)
    c.commit()
    put(c, "list", dict(day=today(), live=len(rows) - found, dead_total=len(want), dead_matched=found))


def get_bars(syms, cfg, adj, start=START):
    out, tok, final = {s: [] for s in syms}, None, market_day()
    end = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    while True:
        r = alpaca("https://data.alpaca.markets/v2/stocks/bars", cfg, symbols=",".join(syms),
                   timeframe="1Day", start=start, end=end, adjustment=adj, feed="sip",
                   limit=10000, page_token=tok)
        for s, b in (r.get("bars") or {}).items():
            out.setdefault(s, []).extend((day(x["t"]), x["o"], x["c"], x["v"]) for x in b
                                         if day(x["t"]) <= final)
        tok = r.get("next_page_token")
        if not tok:
            return out


def safe_bars(syms, cfg, adj, start=START):
    """One bad symbol makes Alpaca reject the whole batch, so split until it is isolated."""
    try:
        return get_bars(syms, cfg, adj, start)
    except urllib.error.HTTPError:
        if len(syms) == 1:
            return {syms[0]: []}
        m = len(syms) // 2
        return {**safe_bars(syms[:m], cfg, adj, start), **safe_bars(syms[m:], cfg, adj, start)}


def merged(adj, raw):
    rw = {b[0]: b[2] for b in raw}
    b = [x for x in adj if x[0] in rw and x[2] > 0 and rw[x[0]] > 0]
    return dict(d=[x[0] for x in b], o=[x[1] for x in b], c=[x[2] for x in b],
                v=[x[3] for x in b], raw=[rw[x[0]] for x in b])


def fetch_prices(c, cfg):
    t = market_day()
    todo = {"SPY": 1, "IWM": 1, **dict(c.execute("select symbol, active from stock order by symbol"))}
    old = dict(c.execute("select symbol, fetched from price"))
    # Delisted prices never change, so those are only fetched once.
    todo = [s for s, active in todo.items() if s not in old or active and old[s] < t]
    # Recently updated stocks only need the last few days, unless a split changed the history.
    quick = [s for s in todo if s in old and t - old[s] < 25]
    whole = [s for s in todo if s not in old or t - old[s] >= 25]
    for i in range(0, len(quick), 200):
        part = quick[i:i + 200]
        step(c, "Updating prices: %d of %d" % (i, len(quick)), False)
        start = iso(t - 35)
        adj, raw = safe_bars(part, cfg, "split", start), safe_bars(part, cfg, "raw", start)
        for s in part:
            new = merged(adj.get(s, []), raw.get(s, []))
            p = unpack_bars(c.execute("select data from price where symbol=?", (s,)).fetchone()[0])
            if not new["d"] or not p["d"]:
                if p["d"]: c.execute("update price set fetched=? where symbol=?", (t, s))
                continue
            k = bisect.bisect_left(p["d"], new["d"][0])
            if k >= len(p["d"]) or p["d"][k] != new["d"][0] or abs(p["c"][k] / new["c"][0] - 1) > .001 \
                    or abs(p["raw"][k] / new["raw"][0] - 1) > .001:
                whole.append(s); continue
            p = {f: list(p[f][:k]) + new[f] for f in FIELDS}
            c.execute("insert or replace into price values(?,?,?)", (s, t, pack_bars(p)))
        c.commit()
    for i in range(0, len(whole), 40):
        part = whole[i:i + 40]
        step(c, "Downloading price history: %d of %d stocks" % (i, len(whole)), False)
        adj, raw = safe_bars(part, cfg, "split"), safe_bars(part, cfg, "raw")
        for s in part:
            c.execute("insert or replace into price values(?,?,?)",
                      (s, t, pack_bars(merged(adj.get(s, []), raw.get(s, [])))))
        c.commit()


REV = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
       "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"]
CASH = ["CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]
LIQUID = ["ShortTermInvestments", "MarketableSecuritiesCurrent",
          "AvailableForSaleSecuritiesDebtSecuritiesCurrent"]
OCF = ["NetCashProvidedByUsedInOperatingActivities",
       "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"]


def quarters(items):
    """{quarter end: (filed, value)} as FIRST reported. Q4 = full year minus Q1-Q3."""
    q, yr = {}, {}
    for x in items:
        if "start" not in x:
            continue
        s, e, f = day(x["start"]), day(x["end"]), day(x["filed"])
        dst = q if 75 <= e - s <= 105 else yr if 345 <= e - s <= 380 else None
        if dst is not None and (e not in dst or f < dst[e][0]):
            dst[e] = (f, x["val"], s)
    for e, (f, v, s) in yr.items():
        if e not in q:
            parts = [q[k] for k in q if q[k][2] >= s - 7 and k < e - 75]
            if len(parts) == 3:
                q[e] = (max([f] + [p[0] for p in parts]), v - sum(p[1] for p in parts), e - 91)
    return {e: (z[0], z[1]) for e, z in q.items()}


def instants(items):
    out = {}
    for x in items:
        e, f = day(x["end"]), day(x["filed"])
        if e not in out or f < out[e][0]:
            out[e] = (f, x["val"])
    return out


def digest(js):
    """Boil a company's SEC facts down to the few series the rules use: [filed, end, value]."""
    g, dei = js.get("facts", {}).get("us-gaap", {}), js.get("facts", {}).get("dei", {})
    def items(src, tag, unit):
        return [x for x in src.get(tag, {}).get("units", {}).get(unit, [])
                if x.get("filed") and x.get("val") is not None]
    rev = {}
    for tag in REV:
        for e, (f, v) in quarters(items(g, tag, "USD")).items():
            if e not in rev or v > rev[e][1]:
                rev[e] = (f, v)
    cash = {}
    for tag in CASH:
        for e, z in instants(items(g, tag, "USD")).items():
            cash.setdefault(e, z)
    extra = {}
    for tag in LIQUID:
        for e, z in instants(items(g, tag, "USD")).items():
            extra[e] = max(extra.get(e, 0), z[1])
    cash = {e: (f, v + extra.get(e, 0)) for e, (f, v) in cash.items()}
    ocf = {}
    for tag in OCF:
        for x in items(g, tag, "USD"):
            if "start" in x:
                s, e, f = day(x["start"]), day(x["end"]), day(x["filed"])
                n = e - s
                if n >= 75 and (e not in ocf or n > ocf[e][2]):
                    ocf[e] = (f, x["val"] * 365.0 / n, n)      # yearly rate
    sh = instants(items(dei, "EntityCommonStockSharesOutstanding", "shares"))
    if len(sh) < 4:
        sh = {}
        for tag in ("WeightedAverageNumberOfDilutedSharesOutstanding",
                    "WeightedAverageNumberOfSharesOutstandingBasic"):
            for e, z in quarters(items(g, tag, "shares")).items():
                if z[1] > 0:
                    sh.setdefault(e, z)
    ser = lambda d: sorted([z[0], e, z[1]] for e, z in d.items())
    return dict(rev=ser(rev), cash=ser(cash), ocf=ser(ocf), sh=[x for x in ser(sh) if x[2] > 0])


def store_facts(c, cfg, k):
    raw = sec("https://data.sec.gov/api/xbrl/companyfacts/CIK%010d.json" % k, cfg)
    try:
        data = digest(json.loads(raw)) if raw else {}
    except (ValueError, KeyError, TypeError):
        data = {}
    c.execute("insert or replace into facts values(?,?,?)", (k, today(), pack(data)))


DEAL_FORMS = {"PREM14A", "DEFM14A", "SC TO-T", "SC 14D9"}      # merger votes and tender offers
FORMS = {"8-K", "424B5", "SC 13D", "SCHEDULE 13D"} | DEAL_FORMS

def events(f, since4):
    """[filed, form, items, accession, document] for the filing types the rules use."""
    out = []
    for form, filed, items, acc, doc in zip(f["form"], f["filingDate"], f["items"],
                                            f["accessionNumber"], f["primaryDocument"]):
        if form in FORMS or form == "4" and day(filed) >= since4:
            out.append([day(filed), form, items or "", acc, doc or ""])
    return out


def store_subs(c, cfg, k):
    raw = sec("https://data.sec.gov/submissions/CIK%010d.json" % k, cfg)
    data = dict(v=2, sic="", ind="", ev=[], more=[])
    if raw:
        try:
            js = json.loads(raw)
            f = js["filings"]
            data = dict(v=2, sic=js.get("sic") or "", ind=js.get("sicDescription") or "",
                        ev=events(f["recent"], today() - R["insider_days"] - 10),
                        more=[[x["name"], day(x["filingFrom"]), day(x["filingTo"])] for x in f.get("files", [])])
        except (ValueError, KeyError, TypeError):
            pass
    c.execute("insert or replace into subs values(?,?,?)", (k, today(), pack(data)))


def fetch_companies(c, cfg):
    t = today()
    for table, store, label, extra in (
            ("facts", store_facts, "financial reports", ""),
            ("subs", store_subs, "filing lists", "and s.cik in (select cik from facts where length(data) > 60)")):
        todo = [r[0] for r in c.execute("""select s.cik from stock s left join %s f using(cik)
            where (f.cik is null or (s.active=1 and f.fetched<?)) %s""" % (table, extra), (t - 30,))]
        for i, k in enumerate(todo, 1):
            store(c, cfg, k)
            if i % 25 == 0 or i == len(todo):
                c.commit()
                step(c, "Downloading company %s: %d of %d" % (label, i, len(todo)), i == len(todo))


# ---------------------------------------------------------------- insiders
def num(x):
    try: return float(x)
    except (TypeError, ValueError): return 0.0


def fetch_insiders(c, cfg):
    """Quarterly SEC files of every insider trade. Keeps open-market buys by officers and directors."""
    done = get(c, "insider_q", [])
    y, q = 2015, 3
    now = dt.date.today()
    while (y, q) < (now.year, (now.month + 2) // 3):
        name = "%dq%d" % (y, q)
        y, q = (y, q + 1) if q < 4 else (y + 1, 1)
        if name in done:
            continue
        step(c, "Downloading insider trades: " + name)
        raw = None
        for folder in ("structureddata", "datastandardsinnovation"):
            try:
                raw = sec("https://www.sec.gov/files/%s/data/insider-transactions-data-sets/%s_form345.zip"
                          % (folder, name), cfg, 3)
            except urllib.error.HTTPError:
                raw = None
            if raw:
                break
        if not raw:
            continue          # not published yet; try again next time
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            names = {n.rsplit("/", 1)[-1].upper(): n for n in z.namelist()}
            def table(n):
                with z.open(names[n]) as fh:
                    yield from csv.DictReader(io.TextIOWrapper(fh, "utf-8", "replace"), delimiter="\t",
                                              quoting=csv.QUOTE_NONE)
            buys = collections.Counter()
            for r in table("NONDERIV_TRANS.TSV"):
                if r["TRANS_CODE"] == "P" and r["TRANS_ACQUIRED_DISP_CD"] == "A":
                    buys[r["ACCESSION_NUMBER"]] += num(r["TRANS_SHARES"]) * num(r["TRANS_PRICEPERSHARE"])
            who = {}
            for r in table("REPORTINGOWNER.TSV"):
                a, role = r["ACCESSION_NUMBER"], r["RPTOWNER_RELATIONSHIP"] or ""
                if a in buys and ("Officer" in role or "Director" in role) and a not in who:
                    who[a] = (r["RPTOWNERNAME"], (r.get("RPTOWNER_TITLE") or "").strip() or
                              ("Officer" if "Officer" in role else "Director"))
            rows = []
            for r in table("SUBMISSION.TSV"):
                a = r["ACCESSION_NUMBER"]
                if a in who and r["DOCUMENT_TYPE"] == "4" and 0 < buys[a] < 1e9:
                    filed = (dt.datetime.strptime(r["FILING_DATE"].title(), "%d-%b-%Y").date() - EPOCH).days
                    rows.append((a, int(r["ISSUERCIK"]), filed, *who[a], buys[a]))
        c.executemany("insert into insider values(?,?,?,?,?,?)", rows)
        done.append(name)
        put(c, "insider_q", done)


def live_form4(c, cfg, cik, ev):
    """Insider filings too new for the quarterly files."""
    for filed, form, _, acc, doc in ev:
        if form != "4" or filed < today() - R["insider_days"] or not doc.endswith(".xml") \
                or c.execute("select 1 from seen4 where acc=?", (acc,)).fetchone() \
                or c.execute("select 1 from insider where acc=?", (acc,)).fetchone():
            continue
        raw = sec("https://www.sec.gov/Archives/edgar/data/%d/%s/%s"
                  % (cik, acc.replace("-", ""), doc.rsplit("/", 1)[-1]), cfg)
        c.execute("insert or ignore into seen4 values(?)", (acc,))
        try:
            x = ET.fromstring(raw or b"")
        except ET.ParseError:
            continue
        if int(num(x.findtext("issuer/issuerCik"))) != cik:
            continue          # this company bought someone else's stock
        val = sum(num(t.findtext("transactionAmounts/transactionShares/value")) *
                  num(t.findtext("transactionAmounts/transactionPricePerShare/value"))
                  for t in x.iter("nonDerivativeTransaction")
                  if t.findtext("transactionCoding/transactionCode") == "P")
        o = x.find("reportingOwner")
        rel = lambda f: (o.findtext("reportingOwnerRelationship/" + f) or "").strip().lower() in ("1", "true")
        if val > 0 and o is not None and (rel("isOfficer") or rel("isDirector")):
            c.execute("insert into insider values(?,?,?,?,?,?)", (
                acc, cik, filed, o.findtext("reportingOwnerId/rptOwnerName"),
                (o.findtext("reportingOwnerRelationship/officerTitle") or "").strip()
                or ("Officer" if rel("isOfficer") else "Director"), val))
    c.commit()


# ---------------------------------------------------------------- news
GOOD = [
    ("Raised guidance", re.compile(r"\b(rais|boost|lift|hik|increas)\w*\b.*\b(guidance|outlook|forecast)\b", re.I)),
    ("Contract win", re.compile(r"\b(wins?|won|awarded|secures?|lands?|receives?|signs?)\b.*\b(contract|order|purchase order|supply agreement)s?\b", re.I)),
    ("Regulatory approval", re.compile(r"\b(FDA|EMA|European Commission)\b.*\b(approv|clear|grants?)\w*|\b(approv|clearance)\w*\b.*\bFDA\b", re.I)),
    ("Positive trial", re.compile(r"\b(phase|trial|study)\b.*\b(met|meets|positive|successful)\b.*", re.I)),
]
NOT_GOOD = re.compile(r"\b(cuts?|lowers?|slash\w*|withdraws?|below|misses|reject\w*|fail\w*|declin\w*|delay\w*|"
                      r"not approv\w*|complete response letter|price target|analyst|lost|cancel\w*|terminat\w*)\b", re.I)
BAD = [
    ("Being bought out", re.compile(r"\b(to be acquired|agrees? to be (acquired|bought)|go(ing)? private|takeover|buyout)\b", re.I)),
    ("Share offering", re.compile(r"\b(public|stock|share|secondary|direct|convertible)\b.*\boffering\b", re.I)),
    ("Investigation or fraud claim", re.compile(r"\b(fraud|subpoena|restate\w*|accounting (issue|irregularit)\w*|short[- ]seller|"
                                              r"(SEC|DOJ|FBI)\b.*\b(prob\w*|investigat\w*|charg\w*))\b", re.I)),
]
LAWYERS = re.compile(r"\b(LLP|law (firm|offices?)|class action|on behalf of|reminds|shareholder alert|investor alert|deadline)\b", re.I)
BAD_ITEMS = {"1.03": "Bankruptcy filing", "3.01": "Delisting notice", "4.02": "Past financials unreliable",
             "3.02": "Private share sale"}


def news_for(c, cfg, sym, d, live):
    """Headlines from the 90 days up to and including day d."""
    r = c.execute("select data from news where symbol=? and day=?", (sym, d)).fetchone()
    if r and not live:
        return unpack(r[0])
    out, tok = [], None
    for _ in range(4):
        js = alpaca("https://data.alpaca.markets/v1beta1/news", cfg, symbols=sym, limit=50, sort="desc",
                    start=iso(d - R["news_days"]) + "T00:00:00Z", end=iso(d) + "T23:59:59Z",
                    include_content="false", page_token=tok)
        for n in js.get("news") or []:
            if len(n.get("symbols") or []) <= 3:        # skip market round-ups
                out.append([day(n["created_at"]), (n.get("headline") or "")[:240], n.get("url") or ""])
        tok = js.get("next_page_token")
        if not tok:
            break
    c.execute("insert or replace into news values(?,?,?)", (sym, d, pack(out)))
    return out


ANNOUNCE = {"1.01", "2.02", "7.01", "8.01"}     # 8-K sections that carry press releases
RAISED = re.compile(r"\b(rais(es|ed|ing)|lift(s|ed|ing)|boost(s|ed|ing)|increas(es|ing)|increased (its|our|the|full|fiscal|annual|20\d\d))\b[^.]{0,90}\b(guidance|outlook)\b|"
                    r"\b(guidance|outlook)\b[^.]{0,25}\b(raised|increased)\b", re.I)
NOT_RAISED = re.compile(r"\b(lower\w*|reduc\w*|withdr\w*|suspend\w*|decreas\w*|cut|cuts|cutting|offset|previously (raised|increased)|"
                        r"dividend|expenses?|capital expenditures?|capex)\b", re.I)


def read_release(raw):
    """[[label, sentence]] of good news found in the press release attached to an 8-K."""
    text = ""
    for part in raw.decode("utf-8", "replace").split("<DOCUMENT>")[1:]:
        if re.match(r"\s*<TYPE>EX-99", part):
            body = part.partition("<TEXT>")[2]
            body = re.sub(r"(?is)<(script|style|head|title)\b.*?</\1>", " ", body)
            body = re.sub(r"(?i)</(p|div|tr|li|h\d)>|<br[^>]*>", "\n", body)
            text = html.unescape(re.sub(r"(?s)<[^>]*>", " ", body)).replace("\xa0", " ")
            break
    lines = [" ".join(x.split()) for x in text.split("\n")]
    lines = [x for x in lines if len(x) > 12]
    out = {}
    # The headline can wrap over a few lines; other kinds of news must be in the headline itself.
    top = " ".join(lines[:6])[:500]
    if not NOT_GOOD.search(top):
        for label, rx in GOOD[1:]:
            m = rx.search(top)
            if m: out.setdefault(label, top[max(0, m.start() - 40):m.end() + 60].strip())
    size = 0
    for x in lines:
        size += len(x)
        if size > 9000:             # past the summary and into tables and legal text
            break
        for sent in re.split(r"(?<=[.;!?])\s+(?=[A-Z])", x):
            if RAISED.search(sent) and not NOT_RAISED.search(sent):
                out.setdefault("Raised guidance", sent[:200])
    return [[k, v] for k, v in out.items()]


def release_for(c, cfg, cik, acc):
    r = c.execute("select data from release where acc=?", (acc,)).fetchone()
    if r:
        return unpack(r[0])
    raw = sec("https://www.sec.gov/Archives/edgar/data/%d/%s/%s.txt" % (cik, acc.replace("-", ""), acc), cfg, limit=700_000)
    out = read_release(raw or b"")
    c.execute("insert or replace into release values(?,?)", (acc, pack(out)))
    return out


def ensure_events(c, cfg, cik, d):
    """The company's filing events, reaching back far enough to cover day d."""
    r = c.execute("select data, fetched from subs where cik=?", (cik,)).fetchone()
    if not r:
        store_subs(c, cfg, cik)
        r = c.execute("select data, fetched from subs where cik=?", (cik,)).fetchone()
    s = unpack(r[0])
    if s.get("v") != 2:             # saved before merger filings were tracked
        store_subs(c, cfg, cik)
        r = c.execute("select data, fetched from subs where cik=?", (cik,)).fetchone()
        s = unpack(r[0])
    need = [m for m in s["more"] if m[1] <= d and m[2] >= d - R["news_days"]]
    if need:
        for m in need:
            raw = sec("https://data.sec.gov/submissions/" + m[0], cfg)
            if raw:
                s["ev"] += events(json.loads(raw), today())
            s["more"].remove(m)
        c.execute("insert or replace into subs values(?,?,?)", (cik, r[1], pack(s)))
    return s


def context(c, cfg, sym, cik, d, live=False):
    """The news, red flags and insider buying that were public by the evening of day d."""
    good, bad, s = [], [], ensure_events(c, cfg, cik, d)
    page = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=%010d" % cik
    for filed, form, items, acc, doc in s["ev"]:
        if not d - R["news_days"] <= filed <= d:
            continue
        link = "https://www.sec.gov/Archives/edgar/data/%d/%s/%s" % (cik, acc.replace("-", ""), doc) if doc else page
        if form in ("SC 13D", "SCHEDULE 13D"):
            good.append(["Large investor stake", filed, "An investor disclosed a stake above 5%", link])
        if form in DEAL_FORMS:
            bad.append(["Being bought out", filed, "Merger or tender offer papers filed", link])
        if form == "8-K" and ANNOUNCE & {x.strip() for x in items.split(",")}:
            good += [[label, filed, text, link] for label, text in release_for(c, cfg, cik, acc)]
        if filed >= d - R["trouble_days"]:
            if form == "424B5":
                bad.append(["Share offering", filed, "Prospectus filed to sell securities", link])
            for it in items.split(","):
                if it.strip() in BAD_ITEMS:
                    bad.append([BAD_ITEMS[it.strip()], filed, "Reported in an SEC 8-K filing", link])
    # Alpaca's free news has no history, so headlines never create a match: the backtest could not
    # have seen them. They are shown for today's stocks, and a red flag in one still counts.
    news_ok, headlines = True, []
    if live:
        try:
            for nd, head, url in news_for(c, cfg, sym, d, live):
                if LAWYERS.search(head) or nd > d:
                    continue
                headlines.append(["Headline", nd, head, url])
                for label, rx in BAD:
                    if rx.search(head) and nd >= d - (R["news_days"] if label == "Being bought out" else R["trouble_days"]):
                        bad.append([label, nd, head, url])
        except Refused:
            news_ok = False
    if live:
        live_form4(c, cfg, cik, s["ev"])
    people = collections.defaultdict(float); titles = {}
    for owner, role, val in c.execute("select owner, role, value from insider where cik=? and filed between ? and ?",
                                      (cik, d - R["insider_days"], d)):
        people[owner] += val; titles[owner] = role
    total = sum(people.values())
    buying = (len(people) >= 2 and total >= R["insider_total"]) or \
             any(v >= R["insider_solo"] and titles[o] != "Director" for o, v in people.items())
    # The same event often arrives twice; show it once.
    newest = lambda x: sorted({tuple(z[:3]): z for z in x}.values(), key=lambda z: -z[1])
    return dict(good=newest(good), bad=newest(bad), news_ok=news_ok, headlines=newest(headlines)[:2], insiders=dict(
        buying=buying, people=len(people), total=total,
        top=[[o, titles[o], v] for o, v in sorted(people.items(), key=lambda z: -z[1])[:3]]))


# ---------------------------------------------------------------- quality
# Rules and pass mark fixed on 2026-12-22, before any Quality result had been seen.
def store_quality(c, cfg, k):
    """Extra financial series, kept apart so the other versions' data never changes."""
    raw = sec("https://data.sec.gov/api/xbrl/companyfacts/CIK%010d.json" % k, cfg)
    out = {}
    try:
        js = json.loads(raw) if raw else {}
        g, base = js.get("facts", {}).get("us-gaap", {}), digest(js)
        def first(kind, *tags):
            got = {}
            for tag in tags:            # earlier names win; later ones only fill gaps
                it = [x for x in g.get(tag, {}).get("units", {}).get("USD", [])
                      if x.get("filed") and x.get("val") is not None]
                for e, z in kind(it).items():
                    got.setdefault(e, z)
            return sorted([z[0], e, z[1]] for e, z in got.items())
        out = dict(rev=base["rev"], ocf=base["ocf"], oi=first(quarters, "OperatingIncomeLoss"),
                   ni=first(quarters, "NetIncomeLoss", "ProfitLoss"), assets=first(instants, "Assets"),
                   eq=first(instants, "StockholdersEquity",
                            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"))
    except (ValueError, KeyError, TypeError):
        pass
    c.execute("insert or replace into quality values(?,?,?)", (k, today(), pack(out)))


def judge_quality(q, d, cap):
    """The four Quality tests, from reports filed before day d. None = the numbers are not available."""
    known = lambda k: {e: v for f, e, v in q.get(k) or [] if f < d}
    rev, ni, ocf, assets, eq = (known(k) for k in ("rev", "ni", "ocf", "assets", "eq"))
    profit = known("oi") or ni          # some companies report no operating income line
    def year(x):
        ends = sorted(x)[-4:]
        return sum(x[e] for e in ends) if len(ends) == 4 and 255 <= ends[-1] - ends[0] <= 290 else None
    sales, earned = year(rev), year(ni)
    if not sales or sales <= 0 or earned is None or not ocf:
        return None
    now = max(rev)
    ago = [e for e in rev if abs(now - e - 365) <= 12]
    bal = sorted(set(assets) & set(eq))
    if not ago or now not in profit or ago[0] not in profit or not bal or rev[now] <= 0 or rev[ago[0]] <= 0 \
            or assets[bal[-1]] <= 0 or d - now > 220 or d - bal[-1] > 220:
        return None
    m1, m0 = profit[now] / rev[now], profit[ago[0]] / rev[ago[0]]
    own, ps = eq[bal[-1]] / assets[bal[-1]], cap / sales
    tests = {"profits": earned > 0 and ocf[max(ocf)] > 0, "rising margins": m1 > m0,
             "balance sheet": own >= R["min_equity"], "price": ps <= R["max_ps"]}
    return dict(ok=all(tests.values()), missing=[k for k, v in tests.items() if not v],
                margin=m1, before=m0, own=own, ps=ps)


def quality_for(c, cfg, cik, d, cap, live=False):
    r = c.execute("select data, fetched from quality where cik=?", (cik,)).fetchone()
    if not r or live and r[1] < today():
        store_quality(c, cfg, cik)
        r = c.execute("select data from quality where cik=?", (cik,)).fetchone()
    return judge_quality(unpack(r[0]), d, cap)


def matches(jump, ctx, quality):
    """Which versions' reason is present?"""
    out = []
    if jump: out.append("1")
    if ctx["good"] and not ctx["bad"]: out.append("2")
    if ctx["insiders"]["buying"]: out.append("3")
    if quality and quality["ok"]: out.append("4")
    return out


def short_interest(sym):
    """Latest share of volume days held short (FINRA). A note only; blank if unavailable."""
    q = json.dumps({"limit": 10, "compareFilters": [
        {"compareType": "EQUAL", "fieldName": "symbolCode", "fieldValue": sym}],
        "dateRangeFilters": [{"fieldName": "settlementDate", "startDate": iso(today() - 50), "endDate": iso(today())}]})
    try:
        r = json.loads(http("https://api.finra.org/data/group/otcMarket/name/consolidatedShortInterest",
                            {"Content-Type": "application/json", "Accept": "application/json"},
                            0.3, "finra", 2, q.encode()) or b"[]")
        x = max(r, key=lambda z: z["settlementDate"])
        return dict(shares=x["currentShortPositionQuantity"], days=x.get("daysToCoverQuantity"),
                    date=x["settlementDate"][:10])
    except Exception:
        return None


# ---------------------------------------------------------------- the rules
class Company:
    """What was publicly known about a company on any given day."""
    def __init__(self, facts, p):
        self.p = p
        self.f = {k: facts.get(k) or [] for k in ("rev", "cash", "ocf", "sh")}
        self.filed = {k: [x[0] for x in v] for k, v in self.f.items()}

    def known(self, k, d):          # only filings dated strictly before day d
        return self.f[k][:bisect.bisect_left(self.filed[k], d)]

    def factor(self, d):            # split factor on day d
        i = max(0, bisect.bisect_right(self.p["d"], d) - 1)
        return self.p["c"][i] / self.p["raw"][i]

    def shares(self, d, ago=0):
        """Share count known on day d (or for about a year earlier), in day-d share terms."""
        k = self.known("sh", d)
        if not k:
            return None
        last = max(k, key=lambda x: x[1])
        if ago:
            old = [x for x in k if 300 <= last[1] - x[1] <= 430]
            if not old:
                return None
            last = min(old, key=lambda x: abs(last[1] - x[1] - 365))
        elif d - last[0] > 400:
            return None
        return last[2] * self.factor(d) / self.factor(last[0])

    def sales(self, d):
        """(latest quarter, growth, previous quarter's growth, days since filed)"""
        q = {x[1]: x for x in self.known("rev", d)}
        if not q:
            return None
        ends = sorted(q)
        def growth(e):
            base = [x for x in ends if abs(e - x - 365) <= 12]
            return q[e][2] / q[base[0]][2] - 1 if base and q[base[0]][2] >= 5e6 else None
        e = ends[-1]
        prev = [x for x in ends if 75 <= e - x <= 105]
        return q[e][2], growth(e), growth(prev[-1]) if prev else None, d - q[e][0]

    def safe(self, d):
        now, old = self.shares(d), self.shares(d, 1)
        if now is None or old is None or now / old - 1 > R["max_dilution"]:
            return False
        o, k = self.known("ocf", d), self.known("cash", d)
        if not o:
            return False
        burn = max(o, key=lambda x: x[1])[2]
        return burn >= 0 or bool(k) and max(k, key=lambda x: x[1])[2] >= -burn * R["min_runway"]


def evaluate(p, facts, spy, every=21, first=252):
    """Yield (index, checks) on breakout days, every 21st day (the baseline) and the last day,
    for days when the stock fits the size, price and liquidity limits."""
    c, v, raw, D = p["c"], p["v"], p["raw"], p["d"]
    n = len(c)
    if n < 253 or not facts.get("rev") or not facts.get("sh"):
        return
    co = Company(facts, p)
    hi, last_high, last_jump = collections.deque(), -999, -999
    vs = sum(v[:50]); dv = sum(c[i] * v[i] for i in range(50))
    for t in range(n):
        while hi and hi[0] < t - 252:
            hi.popleft()
        new_high = t >= 252 and c[t] > c[hi[0]]     # above every close of the past year
        while hi and c[hi[-1]] <= c[t]:
            hi.pop()
        hi.append(t)
        if t >= 50:
            av, adv = vs / 50, dv / 50              # averages of the 50 days BEFORE t
            vs += v[t] - v[t - 50]; dv += c[t] * v[t] - c[t - 50] * v[t - 50]
            if c[t] / c[t - 1] - 1 >= R["jump"] and v[t] >= R["jump_vol"] * av:
                last_jump = t
            brk = new_high and t - last_high > R["base_days"] and v[t] >= R["breakout_vol"] * av
            if t >= first and (brk or t % every == 0 or t == n - 1) \
                    and raw[t] >= R["min_price"] and adv >= R["min_dollar_vol"]:
                sh, s = co.shares(D[t]), co.sales(D[t])
                if sh and s and R["min_cap"] <= sh * raw[t] <= R["max_cap"] \
                        and s[0] >= R["min_qtr_sales"] and s[3] <= R["max_filing_age"]:
                    a, b = spy.get(D[t]), spy.get(D[t - 126])
                    yield t, dict(
                        growth=s[1] is not None and s[2] is not None
                               and s[1] >= R["min_growth"] and s[1] > s[2],
                        jump=t - last_jump <= R["jump_days"], breakout=brk,
                        strength=bool(a and b) and c[t] / c[t - 126] - a / b >= R["beat_spy"],
                        safety=co.safe(D[t])), dict(cap=sh * raw[t], growth=s[1], sample=t % every == 0)
        if new_high:
            last_high = t


def outcome(p, t, iwm, last_day):
    """Buy at the next open; hold about 6 months, or use one of two exit rules.
    None = too recent to judge. After an early exit the money is assumed to sit in cash."""
    c, o, D, n = p["c"], p["o"], p["d"], len(p["c"])
    if t + 1 >= n:
        return None
    end, gone = t + R["hold"], False
    if end >= n:
        if last_day - D[-1] < 30:
            return None
        end, gone = n - 1, True        # delisted or bought out: use the final price
    buy = o[t + 1] or c[t + 1]
    a = bisect.bisect_right(iwm["d"], D[t + 1]) - 1
    b = bisect.bisect_right(iwm["d"], D[end]) - 1
    if a < 0:
        return None
    path = c[t + 1:end + 1]
    ret = c[end] / buy - 1 - R["cost"]
    r = dict(d=D[t], win=max(path) / buy - 1 >= R["win"], loss=min(path) / buy - 1 <= R["loss"],
             ret=ret, ex=ret - (iwm["c"][b] / iwm["o"][a] - 1), gone=gone, trail=ret, fail=ret)
    level = max(c[max(0, t - 252):t] or [c[t]])
    peak, live = buy, {"trail", "fail"}
    for i in range(t + 1, end):
        peak = max(peak, c[i])
        for k, hit in (("trail", c[i] <= peak * (1 - R["trail"])), ("fail", c[i] <= level * (1 - R["fail"]))):
            if k in live and hit:       # seen at the close, sold at the next open
                live.discard(k)
                r[k] = (o[i + 1] or c[i + 1]) / buy - 1 - R["cost"]
        if not live:
            break
    return r


def load(c):
    def bars(s):
        r = c.execute("select data from price where symbol=?", (s,)).fetchone()
        return unpack_bars(r[0]) if r else None
    spy, iwm = bars("SPY"), bars("IWM")
    if not spy or not iwm or len(spy["d"]) < 300 or not iwm["d"]:
        raise Refused("No price data yet. Press Update everything first.")
    def stocks():
        rows = c.execute("""select s.symbol, s.name, s.cik, s.active from stock s join price using(symbol)
                            join facts using(cik) order by s.symbol""").fetchall()
        for s, nm, k, act in rows:
            pb = c.execute("select data from price where symbol=?", (s,)).fetchone()
            fb = c.execute("select data from facts where cik=?", (k,)).fetchone()
            sb = c.execute("select data from subs where cik=?", (k,)).fetchone()
            sub = unpack(sb[0]) if sb else {}
            yield s, nm, k, act, unpack_bars(pb[0]), unpack(fb[0]), sub.get("sic", ""), sub.get("ind", "")
    return spy, iwm, stocks


class Groups:
    """Six-month return of each industry group, sampled every fifth market day."""
    def __init__(self, spy):
        self.spy, self.ix, self.r = spy, {d: i for i, d in enumerate(spy["d"])}, {}

    def add(self, sic, p, tail=False):
        if not sic:
            return
        D, C, raw = p["d"], p["c"], p["raw"]
        for t in range(max(126, len(D) - 12) if tail else 126, len(D)):
            i = self.ix.get(D[t])
            if i is not None and i % 5 == 0 and raw[t] >= R["min_price"]:
                x = C[t] / C[t - 126] - 1
                for g in (sic[:3], sic[:2] + "*"):
                    self.r.setdefault((g, i), array.array("f")).append(x)

    def strong(self, sic, d):
        """Is the typical stock in this industry beating the S&P 500? None = cannot tell."""
        i = bisect.bisect_right(self.spy["d"], d) - 1
        i -= i % 5
        if not sic or i < 126:
            return None
        for g in (sic[:3], sic[:2] + "*"):
            x = self.r.get((g, i))
            if x and len(x) >= 5:
                return st.median(x) > self.spy["c"][i] / self.spy["c"][i - 126] - 1
        return None


def market_up(spy):
    """{day: is the S&P 500 above its 200-day average?}"""
    out, s = {}, 0.0
    for i, x in enumerate(spy["c"]):
        s += x - (spy["c"][i - 200] if i >= 200 else 0)
        if i >= 199:
            out[spy["d"][i]] = x > s / 200
    return out


# ---------------------------------------------------------------- backtest
class Results:
    """Hundreds of thousands of outcomes in a few MB. Loops like a list of dicts."""
    KEYS = ("d", "win", "loss", "ret", "ex")
    def __init__(self):
        self.a = array.array("f")

    def append(self, o):
        self.a.extend(float(o[k]) for k in self.KEYS)

    def __iter__(self):
        for i in range(0, len(self.a), 5):
            yield dict(zip(self.KEYS, self.a[i:i + 5]))


def summary(x):
    rets, win, loss, ex = array.array("f"), 0, 0, 0.0
    for r in x:
        rets.append(r["ret"]); win += r["win"]; loss += r["loss"]; ex += r["ex"]
    n = len(rets)
    return dict(n=n, win=win / n, loss=loss / n, typical=st.median(rets), average=sum(rets) / n,
                ex=ex / n) if n else dict(n=0)


def exit_stats(x, k):
    v = sorted(r[k] for r in x)
    return dict(n=len(v), average=st.mean(v), typical=st.median(v), bad=v[len(v) // 10]) if v else dict(n=0)


def verdict(full, base, cut, fewer_losers=False):
    """fewer_losers: Quality must also drop 30%+ no more often than ordinary stocks."""
    f, b = ([summary(r for r in x if (r["d"] < cut) == early) for early in (True, False)] for x in (full, base))
    if any(x["n"] < 30 for x in f) or not all(x["n"] for x in b):
        return "few"
    return "pass" if all(x["win"] >= 1.5 * y["win"] and x["ex"] > 0
                         and (not fewer_losers or x["loss"] <= y["loss"]) for x, y in zip(f, b)) else "fail"


def backtest(c, cfg):
    step(c, "Backtest: checking every stock since 2016")
    spy, iwm, stocks = load(c)
    last_day, spy_c = iwm["d"][-1], dict(zip(spy["d"], spy["c"]))
    groups, up = Groups(spy), market_up(spy)
    base, brk, cand, used = Results(), Results(), [], 0
    for i, (sym, name, cik, act, p, facts, sic, ind) in enumerate(stocks()):
        step(c, "Backtest: checked %d stocks" % i, False)
        groups.add(sic, p)
        seen, free = False, -1
        for t, ck, info in evaluate(p, facts, spy_c):
            seen = True
            common = all(ck[k] for k in COMMON)
            o = outcome(p, t, iwm, last_day) if info["sample"] or ck["breakout"] else None
            if info["sample"] and o:
                base.append(o)
            if ck["breakout"] and t >= free:
                free = t + R["cooldown"]
                if o: brk.append(o)
            if common:
                cand.append(dict(sym=sym, name=name, cik=cik, sic=sic, t=t, d=p["d"][t], price=p["raw"][t],
                                 jump=ck["jump"], cap=info["cap"], growth=info["growth"], o=o))
        used += seen
    full, pending, free = {v: [] for v in VERSIONS}, collections.Counter(), {}
    rest, rest_free = Results(), {}     # the same breakouts, without Quality
    insiders_ok = len(get(c, "insider_q", [])) >= 0.9 * 4 * (dt.date.today().year - 2016)
    for i, x in enumerate(cand):
        step(c, "Backtest: reading company reports for signal %d of %d" % (i + 1, len(cand)), False)
        ctx = context(c, cfg, x["sym"], x["cik"], x["d"])
        if i % 20 == 0: c.commit()
        ql = quality_for(c, cfg, x["cik"], x["d"], x["cap"])
        if not (ql and ql["ok"]) and x["o"] and x["t"] >= rest_free.get(x["sym"], -1):
            rest_free[x["sym"]] = x["t"] + R["cooldown"]
            rest.append(x["o"])
        for v in matches(x["jump"], ctx, ql):
            if x["t"] < free.get((v, x["sym"]), -1):
                continue
            free[v, x["sym"]] = x["t"] + R["cooldown"]
            if x["o"]:
                why = {"1": "Big up day", "2": ctx["good"][0][0] if ctx["good"] else "",
                       "3": "%d insiders, $%.0fk" % (ctx["insiders"]["people"], ctx["insiders"]["total"] / 1e3),
                       "4": "Margin %.0f%% from %.0f%%, %.1fx sales" % (100 * ql["margin"], 100 * ql["before"], ql["ps"])
                       if ql else ""}[v]
                full[v].append(dict(x["o"], sym=x["sym"], name=x["name"], price=x["price"], cap=x["cap"], why=why,
                                    growth=x["growth"], up=up.get(x["d"]), ind=groups.strong(x["sic"], x["d"])))
            else:
                pending[v] += 1
    c.commit()
    cut = day(SPLIT_DATE)
    spans = {"all": lambda r: True, "before": lambda r: r["d"] < cut, "after": lambda r: r["d"] >= cut}
    by = lambda x: {k: summary(r for r in x if f(r)) for k, f in spans.items()}
    res = dict(when=time.time(), through=last_day, companies=used, base=by(base), breakout=by(brk), rest=by(rest),
               list=get(c, "list", {}), split=SPLIT_DATE[:4], candidates=len(cand), versions={})
    for v, x in full.items():
        res["versions"][v] = dict(
            by(x), pending=pending[v], verdict="none" if v == "3" and not insiders_ok else verdict(x, base, cut, v == "4"),
            exits={k: exit_stats(x, k) for k in ("ret", "trail", "fail")},
            market={k: summary([r for r in x if r["up"] is w]) for k, w in (("up", True), ("down", False))},
            industry={k: summary([r for r in x if r["ind"] is w]) for k, w in (("strong", True), ("weak", False))})
    with open(SIGNALS + ".tmp", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow("version,symbol,name,signal_date,reason,price,market_cap_m,sales_growth_pct,return_pct,vs_iwm_pct,"
                   "trailing_exit_pct,failed_breakout_exit_pct,hit_up50,hit_down30,delisted".split(","))
        safe = lambda s: "'" + s if s[:1] in "=+-@" else s
        for v, x in full.items():
            for r in sorted(x, key=lambda r: r["d"]):
                w.writerow([VERSIONS[v], r["sym"], safe(r["name"]), iso(r["d"]), r["why"], round(r["price"], 2),
                            round(r["cap"] / 1e6), round(100 * r["growth"])] +
                           [round(100 * r[k], 1) for k in ("ret", "ex", "trail", "fail")] +
                           [r["win"], r["loss"], r["gone"]])
    os.replace(SIGNALS + ".tmp", SIGNALS)
    put(c, "backtest", res)
    return res, full, base


# ---------------------------------------------------------------- scan
def scan(c, cfg):
    step(c, "Scan: finding stocks near their highs")
    spy, iwm, stocks = load(c)
    last_day, spy_c = iwm["d"][-1], dict(zip(spy["d"], spy["c"]))
    groups, near = Groups(spy), []
    spy_run = spy["c"][-1] / spy["c"][-127] - 1
    for sym, name, cik, act, p, facts, sic, ind in stocks():
        if not act or not p["d"] or last_day - p["d"][-1] > 5:
            continue
        groups.add(sic, p, tail=True)
        C = p["c"]
        if len(C) >= 253 and C[-1] >= 0.88 * max(C[-253:]) and C[-1] / C[-127] - 1 > spy_run - .05 and facts.get("rev"):
            near.append((sym, cik))
    # Freshen the filings of anything close to a signal, so new earnings count right away.
    for i, (sym, cik) in enumerate(near):
        step(c, "Scan: checking latest filings %d of %d" % (i + 1, len(near)), False)
        for table, store in (("facts", store_facts), ("subs", store_subs)):
            r = c.execute("select fetched from %s where cik=?" % table, (cik,)).fetchone()
            if not r or r[0] < today():
                store(c, cfg, cik)
        if i % 20 == 0: c.commit()
    c.commit()
    keep, hits, watch = {s for s, _ in near}, [], []
    for sym, name, cik, act, p, facts, sic, ind in stocks():
        if sym not in keep:
            continue
        n, C, best = len(p["c"]), p["c"], None
        for t, ck, info in evaluate(p, facts, spy_c, first=max(252, n - 10)):
            row = dict(sym=sym, name=name, cik=cik, day=p["d"][t], price=p["raw"][t], now=p["raw"][-1],
                       cap=info["cap"], growth=info["growth"], ind=ind, jump=ck["jump"], sic=sic,
                       since=C[-1] / C[t] - 1, off=C[-1] / max(C[-253:]) - 1)
            if all(ck[k] for k in COMMON):
                best = row
            elif t == n - 1 and not best and row["off"] > -0.05 and all(ck[k] for k in COMMON if k != "breakout"):
                watch.append(row)
        if best:
            hits.append(best)
    watch = sorted(watch, key=lambda r: -r["off"])[:25]
    news_ok = True
    for i, r in enumerate(hits + watch):
        step(c, "Scan: reading news and insider filings %d of %d" % (i + 1, len(hits + watch)), False)
        ctx = context(c, cfg, r["sym"], r["cik"], last_day, live=True)
        news_ok &= ctx["news_ok"]
        ql = quality_for(c, cfg, r["cik"], last_day, r["cap"], live=True)
        r.update(versions=matches(r["jump"], ctx, ql), quality=ql, good=ctx["good"][:3], bad=ctx["bad"][:3], headlines=ctx["headlines"], insiders=ctx["insiders"],
                 strong=groups.strong(r["sic"], last_day), short=short_interest(r["sym"]))
    found = sorted((r for r in hits if r["versions"]), key=lambda r: (-len(r["versions"]), -r["day"]))
    for r in found:
        for v in r["versions"]:
            if not c.execute("select 1 from pick where version=? and symbol=? and day>?",
                             (v, r["sym"], r["day"] - 90)).fetchone():
                # Logged at today's price, not the breakout price, so the record is honest.
                c.execute("insert or ignore into pick values(?,?,?,?)", (v, r["sym"], last_day, r["now"]))
    c.commit()
    track = []
    for v, s, d, price in c.execute("select * from pick order by day desc, symbol").fetchall():
        r = c.execute("select data from price where symbol=?", (s,)).fetchone()
        p = unpack_bars(r[0]) if r else None
        row = dict(version=v, sym=s, day=d, price=price, ret=None)
        if p and p["d"]:
            ix = lambda q, x: max(0, bisect.bisect_right(q["d"], x) - 1)
            row.update(ret=p["c"][-1] / p["c"][ix(p, d)] - 1, iwm=iwm["c"][-1] / iwm["c"][ix(iwm, d)] - 1,
                       ended=last_day - p["d"][-1] > 10)
        track.append(row)
    res = dict(when=time.time(), through=last_day, found=found, watch=watch, track=track, news_ok=news_ok,
               other=len(hits) - len(found), market=market_up(spy).get(last_day))
    put(c, "scan", res)
    return res


# ---------------------------------------------------------------- jobs
def setup():
    os.makedirs(HOME, exist_ok=True)
    print("Use your Alpaca PAPER keys. They are saved only on this machine.")
    cfg = dict(key=input("Alpaca key ID: ").strip(),
               secret=getpass.getpass("Alpaca secret (typing stays hidden): ").strip(),
               email=input("Your email (the SEC asks for a contact with each download): ").strip())
    if not all(cfg.values()) or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", cfg["email"]):
        sys.exit("All three are needed. Nothing saved.")
    fd = os.open(CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f)
    os.chmod(CONFIG, 0o600)


def update(c, cfg, everything):
    if shutil.disk_usage(HOME).free < 1.5e9:
        raise Refused("Less than 1.5 GB of disk space is free, so the update was stopped.")
    if today() - get(c, "list", {}).get("day", 0) > 6:
        fetch_list(c, cfg)
    fetch_prices(c, cfg)
    if everything:
        fetch_companies(c, cfg)
        fetch_insiders(c, cfg)


def run(job):
    c = db()
    with open(LOCK, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another job is already running."); return 0
        if job == "nightly" and not get(c, "backtest"):
            print("Nothing to do until the first full run is finished."); return 0
        put(c, "job", dict(name=job, start=time.time()))
        error = None
        try:
            cfg = config()
            if job in ("full", "nightly"):
                update(c, cfg, job == "full")
            if job == "study":
                import study
                study.run(c, cfg)
            if job in ("full", "backtest"):
                backtest(c, cfg)
            if job in ("full", "scan", "nightly"):
                scan(c, cfg)
        except Refused as e:
            error = str(e)
        except (urllib.error.URLError, OSError) as e:
            error = "A download failed (%s). Run it again to pick up where it left off." % e
        except Exception as e:
            put(c, "job", dict(name=job, end=time.time(), error="Unexpected problem: %s: %s" % (type(e).__name__, e)))
            raise
        put(c, "job", dict(name=job, end=time.time(), error=error))
        if error:
            print("STOPPED: " + error)
        return 1 if error else 0


def main():
    cmd = sys.argv[1] if len(sys.argv) == 2 else ""
    if cmd == "setup": setup()
    elif cmd in ("full", "backtest", "scan", "nightly", "study"): sys.exit(run(cmd))
    else: print(__doc__)


if __name__ == "__main__":
    main()
