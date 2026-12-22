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

import csv
if os.path.exists(E.SIGNALS):
    n = collections.Counter()
    with open(E.SIGNALS, newline="") as f:
        for r in csv.DictReader(f): n[r["version"], r["signal_date"][:4]] += 1
    print("\nSIGNALS BY YEAR")
    for v in E.VERSIONS.values(): print(v, *("%s:%d" % (y, k) for (w, y), k in sorted(n.items()) if w == v))

seen, reason, sample = 0, collections.Counter(), collections.defaultdict(list)
for acc, data in c.execute("select acc, data from release order by substr(acc, -6)"):
    seen += 1
    for label, text in E.unpack(data):
        reason[label] += 1
        if len(sample[label]) < 6: sample[label].append("%s  %s" % (acc, text[:170]))
print("\nANNOUNCEMENTS READ", seen, dict(reason))
for label, x in sample.items():
    print(label)
    for t in x: print("   ", t)
