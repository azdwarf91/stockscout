"""Read-only check of the backtest and its news. Prints results and headlines, never keys. See README."""
import collections, os, sys
sys.path.insert(0, os.environ.get("SWING_APP", "/opt/swingscout"))
import engine as E

c = E.db()
b = E.get(c, "backtest")
if not b:
    sys.exit("No backtest results yet.")
p = lambda x: "%4.0f%%" % (100 * x)
print("RESULTS  count  +50%  -30%  typical average vs-index")
def show(name, r):
    print("%-22s %6d" % (name, r["n"]), *([p(r[k]) for k in ("win", "loss", "typical", "average", "ex")] if r["n"] else []))
for k in ("all", "before", "after"):
    show("ordinary " + k, b["base"][k])
for v, name in E.VERSIONS.items():
    x = b["versions"][v]
    for k in ("all", "before", "after"): show(name + " " + k, x[k])
    for k in ("up", "down"): show(name + " market " + k, x["market"][k])
    for k in ("strong", "weak"): show(name + " industry " + k, x["industry"][k])
    for k, e in x["exits"].items():
        if e["n"]: print("  exit %-6s typical %s average %s worst-tenth %s" % (k, p(e["typical"]), p(e["average"]), p(e["bad"])))
print("candidates", b["candidates"], "insider quarters", len(E.get(c, "insider_q", [])))

year, bad, sample = collections.defaultdict(collections.Counter), collections.Counter(), {}
last = c.execute("select max(day) from news").fetchone()[0]
for sym, d, data in c.execute("select symbol, day, data from news where day < ?", (last or 0,)):
    y, rows = E.iso(d)[:4], E.unpack(data)
    n = year[y]
    n["signals"] += 1; n["headlines"] += len(rows); n["none"] += not rows
    good = [h for _, h, _ in rows if not E.NOT_GOOD.search(h) and any(r.search(h) for _, r in E.GOOD)]
    labels = {l for nd, h, _ in rows if not E.LAWYERS.search(h) for l, r in E.BAD if r.search(h)}
    n["good"] += bool(good); n["flagged"] += bool(labels); bad.update(labels)
    if rows and not good: sample[y] = [sym] + [h[:95] for _, h, _ in rows[:3]]
print("\nNEWS BY YEAR  signals, no-headlines, headlines, with-reason, red-flagged")
for y in sorted(year): print(y, *(year[y][k] for k in ("signals", "none", "headlines", "good", "flagged")))
print("red flags", dict(bad))
for y in sorted(sample): print(y, *sample[y], sep=" | ")

print("\nLIVE TEST (all articles, before any filtering)")
for sym, a, z in (("ETSY", "2017-05-01", "2017-08-10"), ("ENPH", "2019-05-01", "2019-08-10"), ("CROX", "2021-05-01", "2021-08-10"),
                  ("CELH", "2024-01-15", "2024-03-15"), ("ATEN", "2026-10-15", "2026-12-15")):
    try:
        r = E.alpaca("https://data.alpaca.markets/v1beta1/news", E.config(), symbols=sym, limit=50, sort="desc",
                     start=a + "T00:00:00Z", end=z + "T23:59:59Z", include_content="false")
        n = r.get("news") or []
        print(sym, a[:4], "articles", len(n), "with 3 or fewer stocks", sum(len(x.get("symbols") or []) <= 3 for x in n),
              "more pages", bool(r.get("next_page_token")), "|", " | ".join((x.get("headline") or "")[:80] for x in n[:2]))
    except Exception as e:
        print(sym, a[:4], type(e).__name__, str(e)[:120])
