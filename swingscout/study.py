"""Before the jump: what did stocks look like before a big run, and does it differ from what came before a crash?

Every tenth market day, each stock that fits the size and trading limits becomes one sample. Clues use only what
was known that evening. Then we look at the next 63 market days: did it first gain 50% (run) or lose 30% (crash)?

Fixed on 2026-12-22, before any result was seen:
  1. Find     through 2021   Rank single clues, pairs of clues, and three combined scores. Keep up to 20 that had
                             runs 1.5x+ as often as normal and crashes no more often than normal.
  2. Narrow   2022-2023      Keep those with runs 1.25x+ and crashes no more often than normal. Pick ONE.
  3. Test     2024 onward    One try. Pass = 30+ separate signals, runs 1.5x+, crashes no more often than normal,
                             and a better average than the small-company index.
If nothing survives step 2, the final years are never touched. The study runs once; the result stands.
"""
import array, bisect, collections, math, statistics as st, time
import engine as E

AHEAD, EVERY, UP, DOWN, SPIKE = 63, 10, 0.50, -0.30, 0.25
STAGES = (("find", 0, E.day("2022-01-01")), ("narrow", E.day("2022-01-01"), E.day("2024-01-01")),
          ("test", E.day("2024-01-01"), 10 ** 6))
# (key, when, words for the top fifth, words for the bottom fifth)
CLUES = [
    ("size", "Months", "Larger companies", "Smaller companies"),
    ("year", "Months", "Strongest past year", "Weakest past year"),
    ("half", "Months", "Strongest past 6 months", "Weakest past 6 months"),
    ("high", "Months", "Closest to 52-week high", "Furthest below 52-week high"),
    ("base", "Months", "Widest 3-month price range", "Flattest 3-month price range"),
    ("wild", "Months", "Jumpiest price", "Calmest price"),
    ("grow", "Months", "Fastest sales growth", "Slowest sales growth"),
    ("accel", "Months", "Sales growth speeding up most", "Sales growth slowing most"),
    ("ps", "Months", "Most expensive for its sales", "Cheapest for its sales"),
    ("insider", "Months", "Most insider buying", None),
    ("dilute", "Months", "Most new shares issued", "Fewest new shares, or buybacks"),
    ("group", "Months", "Strongest industry, 3 months", "Weakest industry, 3 months"),
    ("month", "Weeks", "Strongest past month", "Weakest past month"),
    ("vsgroup", "Weeks", "Beating its industry most, past month", "Trailing its industry most, past month"),
    ("squeeze", "Weeks", "Price swings growing", "Price swings shrinking"),
    ("volume", "Weeks", "Volume rising most, past month", "Volume drying up most, past month"),
    ("upvol", "Weeks", "Most volume on up days", "Most volume on down days"),
    ("dollar", "Weeks", "Most heavily traded", "Most thinly traded"),
    ("week", "Days", "Strongest past week", "Weakest past week"),
    ("burst", "Days", "Biggest volume burst, past week", "Quietest volume, past week"),
    ("bigday", "Days", "Biggest single up day, past 2 weeks", "No big up day, past 2 weeks"),
    ("gaps", "Days", "Opening higher most often", "Opening lower most often"),
    ("finish", "Days", "Rising during the day most often", "Fading during the day most often"),
    ("report", "Days", "Longest since results (next ones due)", "Results just out"),
]
KEYS = [k[0] for k in CLUES]
NF, NAN = len(CLUES), float("nan")


# ---------------------------------------------------------------- samples
class Samples:
    def __init__(self):
        self.x = array.array("f")                       # NF raw clues per sample
        self.day, self.end = array.array("i"), array.array("i")
        self.stock, self.sic = array.array("i"), array.array("i")
        self.first = array.array("b")                   # 1 run first, -1 crash first, 0 neither
        self.spike = array.array("b")
        self.ex = array.array("f")

    def __len__(self): return len(self.day)


def clues(p, t, co, buys, D):
    """The raw clue values for one stock on one evening, or None if it is outside the limits."""
    c, v, o, raw = p["c"], p["v"], p["o"], p["raw"]
    if raw[t] < E.R["min_price"]:
        return None
    v50 = v[t - 49:t + 1]
    dollar = sum(a * b for a, b in zip(c[t - 49:t + 1], v50)) / 50
    if dollar < E.R["min_dollar_vol"]:
        return None
    sh, s = co.shares(D), co.sales(D)
    if not sh or not s or not E.R["min_cap"] <= sh * raw[t] <= E.R["max_cap"] \
            or s[0] < E.R["min_qtr_sales"] or s[3] > E.R["max_filing_age"]:
        return None
    cap, old = sh * raw[t], co.shares(D, 1)
    r = [c[i] / c[i - 1] - 1 for i in range(t - 125, t + 1)]
    sd = lambda x: math.sqrt(sum(a * a for a in x) / len(x)) or 1e-6
    year, quarter = c[t - 252:t + 1], c[t - 62:t + 1]
    v126, v21, v5 = sum(v[t - 125:t + 1]) / 126 or 1, v[t - 20:t + 1], sum(v[t - 4:t + 1]) / 5
    up = sum(b for a, b in zip(r[-21:], v21) if a > 0)
    a = bisect.bisect_left(buys[0], D - E.R["insider_days"]); b = bisect.bisect_right(buys[0], D)
    bought = buys[1][b] - buys[1][a]
    return dict(
        size=cap, year=c[t] / c[t - 252] - 1, half=c[t] / c[t - 126] - 1, high=c[t] / max(year),
        base=max(quarter) / min(quarter), wild=sd(r[-63:]), grow=NAN if s[1] is None else s[1],
        accel=NAN if s[1] is None or s[2] is None else s[1] - s[2], ps=cap / (4 * s[0]),
        insider=bought / cap if bought else NAN, dilute=NAN if old is None else sh / old - 1, group=NAN,
        month=c[t] / c[t - 21] - 1, vsgroup=NAN, squeeze=sd(r[-21:]) / sd(r), volume=sum(v21) / 21 / v126,
        upvol=up / (sum(v21) or 1), dollar=dollar, week=c[t] / c[t - 5] - 1, burst=v5 / (sum(v50) / 50 or 1),
        bigday=max(r[-10:]), gaps=sum(o[i] / c[i - 1] - 1 > 0 for i in range(t - 19, t + 1)) + r[-1] / 100,
        finish=sum(c[i] > o[i] for i in range(t - 19, t + 1)) + r[-1] / 100, report=s[3],
        _quarter=c[t] / c[t - 63] - 1)


def ahead(p, t, last_day):
    """(first, spike, last index) over the next 63 market days, buying at the next open. None = too recent."""
    c, o, n = p["c"], p["o"], len(p["c"])
    end = t + AHEAD
    if end >= n:
        if last_day - p["d"][-1] < 30 or t + 1 >= n:
            return None
        end = n - 1                                     # delisted or bought out
    buy, first = o[t + 1] or c[t + 1], 0
    for i in range(t + 1, end + 1):
        g = c[i] / buy - 1
        if g >= UP or g <= DOWN:
            first = 1 if g >= UP else -1
            break
    spike = any(c[i] / c[max(t, i - 2)] - 1 >= SPIKE for i in range(t + 1, min(end, t + 10) + 1))
    return first, int(spike), end


def collect(c):
    spy, iwm, stocks = E.load(c)
    last, S = iwm["d"][-1], Samples()
    dates = {d for i, d in enumerate(spy["d"]) if i % EVERY == 0}
    quarter = array.array("f")
    for n, (sym, name, cik, act, p, facts, sic, ind) in enumerate(stocks()):
        E.step(c, "Study: collecting samples, %d stocks done" % n, False)
        if len(p["c"]) < 260 or not facts.get("rev") or not facts.get("sh"):
            continue
        rows = c.execute("select filed, value from insider where cik=? order by filed", (cik,)).fetchall()
        tot = [0.0]
        for _, val in rows: tot.append(tot[-1] + val)
        buys, co = ([r[0] for r in rows], tot), E.Company(facts, p)
        for t in range(252, len(p["c"]) - 1):
            if p["d"][t] not in dates:
                continue
            f = clues(p, t, co, buys, p["d"][t])
            a = ahead(p, t, last) if f else None
            if not a:
                continue
            first, spike, end = a
            i, j = (bisect.bisect_right(iwm["d"], p["d"][z]) - 1 for z in (t + 1, end))
            if i < 0:
                continue
            S.x.extend(f[k] for k in KEYS); quarter.append(f["_quarter"])
            S.day.append(p["d"][t]); S.end.append(p["d"][end]); S.stock.append(n)
            S.sic.append(int(sic[:2]) if sic[:2].isdigit() else 0)
            S.first.append(first); S.spike.append(spike)
            S.ex.append(p["c"][end] / (p["o"][t + 1] or p["c"][t + 1]) - 1 - E.R["cost"]
                        - (iwm["c"][j] / iwm["o"][i] - 1))
    # Industry clues need every stock on the date, so they are filled in afterwards.
    ig, iv, im = KEYS.index("group"), KEYS.index("vsgroup"), KEYS.index("month")
    peers = collections.defaultdict(list)
    for i in range(len(S)):
        if S.sic[i]: peers[S.day[i], S.sic[i]].append(i)
    for idx in peers.values():
        if len(idx) >= 5:
            q, m = st.median(quarter[i] for i in idx), st.median(S.x[i * NF + im] for i in idx)
            for i in idx:
                S.x[i * NF + ig], S.x[i * NF + iv] = q, S.x[i * NF + im] - m
    return S


# ---------------------------------------------------------------- analysis
ones = lambda m: bin(m).count("1")

def mask(flags):
    """A list of true/false as one big integer, so that comparing patterns is quick and small."""
    return int("".join("1" if f else "0" for f in reversed(flags)) or "0", 2)


def fifths(S):
    """Each clue ranked against the other stocks on the same date: 1 lowest fifth to 5 highest, 0 unknown."""
    by = collections.defaultdict(list)
    for i, d in enumerate(S.day): by[d].append(i)
    q = [bytearray(len(S)) for _ in KEYS]
    for idx in by.values():
        for f in range(NF):
            v = sorted((S.x[i * NF + f], i) for i in idx if S.x[i * NF + f] == S.x[i * NF + f])
            if KEYS[f] == "insider":                    # most companies have none, so any real buying ranks
                for k, (_, i) in enumerate(v): q[f][i] = 5 if k >= len(v) // 2 else 4
            elif len(v) >= 25:
                for k, (_, i) in enumerate(v): q[f][i] = 1 + 5 * k // len(v)
    return q, by


def analyze(S, note=lambda t: None):
    n = len(S)
    note("Study: ranking %d samples" % n)
    q, by = fifths(S)
    # A sample belongs to a step only if its whole 63 days fit inside that step's years.
    span = {k: mask([a <= S.day[i] and S.end[i] < b for i in range(n)]) for k, a, b in STAGES}
    run, crash, spike = mask([x == 1 for x in S.first]), mask([x == -1 for x in S.first]), mask([x == 1 for x in S.spike])
    norm = {k: (ones(m), ones(m & run), ones(m & crash)) for k, m in span.items()}
    if not all(all(x) for x in norm.values()):
        raise E.Refused("Not enough history to run the study.")

    def lifts(m, k):
        """How often runs and crashes followed, compared with normal. Pulled toward 1 when there are few samples."""
        N, u, d = norm[k]
        s = m & span[k]; a = ones(s)
        return a, (ones(s & run) + 200 * u / N) / (a + 200) / (u / N), (ones(s & crash) + 200 * d / N) / (a + 200) / (d / N)

    single = {}
    for f, (key, when, hi, lo) in enumerate(CLUES):
        for v, words in ((5, hi), (1, lo)):
            if words: single[f, v] = (words, mask([b == v for b in q[f]]))
    # What came before, from the first period only
    m0 = span["find"]; N, u, d = norm["find"]; w = ones(m0 & spike)
    before = []
    for (f, v), (words, m) in single.items():
        s = m & m0
        before.append(dict(clue=words, when=CLUES[f][1], all=ones(s) / N, run=ones(s & run) / u,
                           crash=ones(s & crash) / d, spike=ones(s & spike) / w if w else 0))

    note("Study: comparing patterns")
    pats = [(words, m) for words, m in single.values()]
    keys = list(single)
    pats += [("%s + %s" % (single[a][0], single[b][0].lower()), single[a][1] & single[b][1])
             for i, a in enumerate(keys) for b in keys[i + 1:] if a[0] != b[0]]
    # Combined scores: every clue votes with the odds it showed in the first period.
    vote = []
    for f in range(NF):
        w1 = [(0.0, 0.0)]
        for v in range(1, 6):
            a, x, y = lifts(mask([b == v for b in q[f]]), "find")
            w1.append((math.log(x), math.log(y)))
        vote.append(w1)
    for words, wu, wd in (("Combined score: runs", 1, 0), ("Combined score: runs, not crashes", 1, -1),
                          ("Combined score: runs, strongly not crashes", 1, -2)):
        score = [sum(wu * vote[f][q[f][i]][0] + wd * vote[f][q[f][i]][1] for f in range(NF)) for i in range(n)]
        flag = bytearray(n)
        for idx in by.values():
            for i in sorted(idx, key=lambda i: -score[i])[:max(1, len(idx) // 20)]: flag[i] = 1
        pats.append((words + " (top 5%)", mask(flag)))

    edge = lambda x: math.log(x[1] / x[2])
    good = []
    for words, m in pats:
        a = lifts(m, "find")
        if a[0] >= 500 and a[1] >= 1.5 and a[2] <= 1.0 and \
                len({S.stock[i] for i in bits(m & m0)}) >= 60:
            good.append((edge(a), words, m, a))
    good.sort(key=lambda x: -x[0])
    kept, table = [], []
    for e, words, m, a in good[:20]:
        b = lifts(m, "narrow")
        ok = b[0] >= 150 and b[1] >= 1.25 and b[2] <= 1.0
        table.append(dict(pattern=words, find=a, narrow=b, ok=ok))
        if ok: kept.append((min(e, edge(b)), words, m))
    out = dict(when=time.time(), samples=n, patterns=len(pats), passed_find=len(good), table=table, kept=len(kept),
               before=before, normal={k: dict(n=x[0], run=x[1] / x[0], crash=x[2] / x[0]) for k, x in norm.items()},
               spikes=w / N, events={k: episodes(S, span["find"] & m) for k, m in (("run", run), ("crash", crash), ("spike", spike))},
               final=None)
    if kept:
        _, words, m = max(kept, key=lambda x: x[0])
        got, free = [], {}
        for i in sorted(bits(m & span["test"]), key=lambda i: S.day[i]):
            if S.day[i] >= free.get(S.stock[i], 0):     # one signal per stock until its 63 days are over
                free[S.stock[i]] = S.end[i]; got.append(i)
        N, u, d = norm["test"]; k = len(got)
        r, x = (sum(S.first[i] == z for i in got) / k if k else 0 for z in (1, -1))
        ex = sum(S.ex[i] for i in got) / k if k else 0
        out["final"] = dict(pattern=words, n=k, run=r, crash=x, ex=ex,
                            typical=st.median(S.ex[i] for i in got) if k else 0,
                            verdict="few" if k < 30 else "pass" if r >= 1.5 * u / N and x <= d / N and ex > 0 else "fail")
    return out


def bits(m):
    s = bin(m)[:1:-1]
    i = s.find("1")
    while i >= 0:
        yield i
        i = s.find("1", i + 1)


def episodes(S, m):
    """Separate events, counting repeated samples of the same one once."""
    count, last = 0, {}
    for i in sorted(bits(m), key=lambda i: S.day[i]):
        if S.day[i] - last.get(S.stock[i], -999) > 95: count += 1
        last[S.stock[i]] = S.day[i]
    return count


def minute_history(cfg):
    """Does this Alpaca plan really return minute prices for past years?"""
    out = {}
    for y in (2017, 2020, 2023, 2026):
        try:
            r = E.alpaca("https://data.alpaca.markets/v2/stocks/bars", cfg, symbols="CROX", timeframe="1Min", feed="sip",
                         start="%d-06-06T13:30:00Z" % y, end="%d-06-06T20:00:00Z" % y, limit=1000)
            if not (r.get("bars") or {}).get("CROX"):   # that date may be a weekend or holiday
                r = E.alpaca("https://data.alpaca.markets/v2/stocks/bars", cfg, symbols="CROX", timeframe="1Min", feed="sip",
                             start="%d-06-08T13:30:00Z" % y, end="%d-06-09T20:00:00Z" % y, limit=1000)
            out[str(y)] = len((r.get("bars") or {}).get("CROX") or [])
        except (E.Refused, OSError):
            out[str(y)] = -1
    return out


def run(c, cfg):
    if E.get(c, "study"):
        raise E.Refused("The study has already run. Its result stands.")
    S = collect(c)
    if len(S) < 5000:
        raise E.Refused("Not enough history to run the study.")
    res = analyze(S, lambda t: E.step(c, t))
    res["minutes"] = minute_history(cfg)
    E.put(c, "study", res)
    return res
