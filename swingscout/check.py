"""Read-only check of the backtest and its news. Prints results and headlines, never keys. See README."""
import collections, csv, os, sys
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
    if v not in b["versions"]: continue
    x = b["versions"][v]
    print("--", name, "verdict:", x["verdict"])
    for k in ("all", "before", "after"): show(name + " " + k, x[k])
    for k in ("up", "down"): show(name + " market " + k, x["market"][k])
    for k in ("strong", "weak"): show(name + " industry " + k, x["industry"][k])
    for k, e in x["exits"].items():
        if e["n"]: print("  exit %-6s typical %s average %s worst-tenth %s" % (k, p(e["typical"]), p(e["average"]), p(e["bad"])))
for k in ("all", "before", "after"):
    if "rest" in b: show("without Quality " + k, b["rest"][k])
print("candidates", b["candidates"], "insider quarters", len(E.get(c, "insider_q", [])))

if os.path.exists(E.SIGNALS):
    n = collections.Counter()
    with open(E.SIGNALS, newline="") as f:
        for r in csv.DictReader(f): n[r["version"], r["signal_date"][:4]] += 1
    print("\nSIGNALS BY YEAR")
    for v in E.VERSIONS.values(): print(v, *("%s:%d" % (y, k) for (w, y), k in sorted(n.items()) if w == v))

rows = {}
for cik, data in c.execute("select cik, data from quality"):
    q = E.unpack(data)
    rows[cik] = [k for k in ("rev", "oi", "ni", "ocf", "assets", "eq") if q.get(k)]
print("\nQUALITY DATA companies", len(rows), {k: sum(k in x for x in rows.values()) for k in ("rev", "oi", "ni", "ocf", "assets", "eq")})
if os.path.exists(E.SIGNALS):
    with open(E.SIGNALS, newline="") as f:
        q = [r for r in csv.DictReader(f) if r["version"] == "Quality"]
    for r in q[::max(1, len(q) // 12)]:
        print("  ", r["symbol"], r["signal_date"], r["reason"], "| return", r["return_pct"])
