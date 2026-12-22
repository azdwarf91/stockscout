#!/usr/bin/env python3
"""Swing Scout site. Shows results and starts jobs. Cannot place orders."""
import fcntl, hashlib, hmac, html, http.server, json, os, secrets, ssl, subprocess, sys, threading, time
import urllib.parse
import engine as E

PORT = int(os.environ.get("SWING_PORT", "8443"))
PROXY = os.environ.get("SWING_PROXY")     # set by connect.sh: only the droplet's own web server can reach us
SECRET = os.path.join(E.HOME, "login.json")
CERT, KEY = os.path.join(E.HOME, "cert.pem"), os.path.join(E.HOME, "key.pem")
SESSIONS, FAILS = {}, []            # token -> (expiry, form token); recent failed logins
JOBS = {"full": "Update everything", "backtest": "Run backtest", "scan": "Run scan", "study": "Run the study"}
RUNNING = {"full": "Updating everything", "backtest": "Running the backtest", "scan": "Running the scan",
           "nightly": "Running the nightly scan", "study": "Running the Before the jump study"}
e = lambda x: html.escape(str(x), quote=True)


# ---------------------------------------------------------------- password
def scramble(pw, salt):
    return hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def set_password():
    import getpass
    while True:
        a = getpass.getpass("Choose a password for the site (12+ characters, typing stays hidden): ")
        if len(a) < 12: print("Too short."); continue
        if a == getpass.getpass("Type it again: "): break
        print("Those did not match.")
    salt = secrets.token_bytes(16)
    fd = os.open(SECRET, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(dict(salt=salt.hex(), hash=scramble(a, salt)), f)


def password_ok(pw):
    with open(SECRET) as f:
        s = json.load(f)
    return hmac.compare_digest(scramble(pw, bytes.fromhex(s["salt"])), s["hash"])


# ---------------------------------------------------------------- page pieces
CSS = """
:root{--paper:#e8eef0;--sheet:#f8fbfb;--ink:#12303a;--soft:#4c666f;--line:#bccbd0;--petrol:#0b5a6b;--mark:#d79a00;
--up:#17683f;--down:#a5321f}
@media(prefers-color-scheme:dark){:root{--paper:#10252c;--sheet:#183139;--ink:#e6f0f2;--soft:#a3bac1;--line:#36525b;
--petrol:#5fc0d3;--mark:#f0b93a;--up:#6fd09c;--down:#ff9a85}}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);
font:17px/1.5 "Avenir Next","Segoe UI Variable Text","Segoe UI",Roboto,sans-serif;font-variant-numeric:tabular-nums}
main,header{max-width:900px;margin:auto;padding:0 18px}header{padding-top:22px;display:flex;justify-content:space-between;
align-items:baseline;gap:12px}
h1{font-size:25px;margin:0;font-weight:700;letter-spacing:-.01em}h2{font-size:21px;margin:42px 0 6px;font-weight:700}
h3{font-size:18px;margin:0;font-weight:700}p{margin:6px 0;max-width:68ch}.soft{color:var(--soft);font-size:15px}
a{color:var(--petrol);text-underline-offset:3px}nav{display:flex;gap:0 20px;flex-wrap:wrap;margin-top:12px}
nav a{padding:6px 0;font-weight:600}
button{font:inherit;font-weight:600;min-height:46px;padding:8px 18px;border-radius:4px;border:1.5px solid var(--petrol);
background:transparent;color:var(--petrol);cursor:pointer}button.main{background:var(--petrol);color:var(--sheet)}
button:disabled{opacity:.45;cursor:default}button.link{border:0;padding:0;min-height:0;font-weight:400;text-decoration:underline}
:focus-visible{outline:3px solid var(--mark);outline-offset:2px}
.row{display:flex;gap:10px;flex-wrap:wrap;margin:14px 0}.note{border-left:4px solid var(--mark);padding:4px 14px;margin:16px 0}
.note.bad{border-color:var(--down)}.up{color:var(--up)}.down{color:var(--down)}
.version{padding:18px 0;border-bottom:1px solid var(--line)}.head{display:flex;justify-content:space-between;gap:12px;align-items:baseline}
.verdict{font-weight:700;white-space:nowrap}
.gauge{position:relative;height:26px;background:var(--sheet);border:1px solid var(--line);margin:12px 0 4px}
.gauge i{position:absolute;left:0;top:0;bottom:0;background:var(--petrol)}
.gauge b{position:absolute;top:-6px;bottom:-6px;width:3px;background:var(--mark)}
table{border-collapse:collapse;width:100%;font-size:16px}th,td{text-align:right;padding:8px 0 8px 12px;border-bottom:1px solid var(--line)}
th{font-weight:600;color:var(--soft);font-size:14px;vertical-align:bottom}th:first-child,td:first-child{text-align:left;padding-left:0}
.wide{overflow-x:auto}details{margin-top:10px}summary{cursor:pointer;color:var(--petrol);font-weight:600;padding:8px 0}
.stock{padding:16px 0;border-bottom:1px solid var(--line)}.stock ul{margin:6px 0;padding-left:20px}.stock li{margin:4px 0}
.multi{border-left:4px solid var(--petrol);padding-left:14px}
input{font:inherit;width:100%;padding:11px;border:1.5px solid var(--line);border-radius:4px;background:var(--sheet);color:var(--ink)}
.login{max-width:360px;margin:16vh auto;padding:0 18px}.login button{width:100%;margin-top:12px}
"""


def shell(body, refresh=False):
    return ("<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,"
            "initial-scale=1'><meta name=robots content=noindex><title>Swing Scout</title>%s<style>%s</style></head><body>%s"
            "</body></html>" % ("<meta http-equiv=refresh content=10>" if refresh else "", CSS, body))


def pct(x, sign=True):
    return "–" if x is None else ("%+.0f%%" if sign else "%.0f%%") % (100 * x)

def tone(x):
    return "<span class=%s>%s</span>" % ("up" if x > 0 else "down", pct(x)) if x is not None else "–"

def date(d):
    x = E.EPOCH + E.dt.timedelta(days=int(d))
    return x.strftime("%b ") + "%d, %d" % (x.day, x.year)

def ago(ts):
    m = max(0, int((time.time() - ts) / 60))
    return "just now" if m < 1 else "%d min ago" % m if m < 60 else "%d hr ago" % (m // 60) if m < 1440 \
        else "%d day%s ago" % (m // 1440, "" if m < 2880 else "s")

def link(url, text):
    ok = str(url).startswith(("https://", "http://"))
    return "<a href='%s' rel='noopener noreferrer' target=_blank>%s</a>" % (e(url), e(text)) if ok else e(text)

def running():
    try:
        with open(E.LOCK, "a") as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True


ABOUT = {"1": "Reason: an 8%+ up day on heavy volume in the past 60 trading days",
         "2": "Reason: a company announcement of raised guidance, a contract, an approval, or good trial results, or a new 5% investor, with no red flags",
         "3": "Reason: executives or directors bought their own stock in the past 6 months",
         "4": "Reason: profitable, margins rising from a year ago, owners hold 30%+ of assets, and priced at 5 times sales or less"}
VERDICT = {"pass": ("Passed", "up"), "fail": ("Failed", "down"), "few": ("Too few signals", "soft"),
           "none": ("No data", "soft")}


def scoreboard(b):
    if not b:
        return "<p>No results yet. Press Update everything. The first run will probably take a few hours, and you can close this page.</p>"
    o = ["<p>Each signal was bought the next morning and held about 6 months. Backtest run %s on %s companies.</p>"
         % (ago(b["when"]), format(b["companies"], ","))]
    base = b["base"]["all"]
    if not base["n"]:
        return "<p class=note>The backtest ran, but no stock fit the size and trading limits. Run Update everything again.</p>"
    rates = [x["all"].get("win", 0) for x in b["versions"].values()]
    top = max(rates + [1.5 * base["win"], .1]) * 1.15
    o.append("<p class=soft>The bar shows how often a signal gained 50%% or more. The gold line is the pass mark: "
             "1.5 times the rate for ordinary stocks of similar size, which was %s.</p>" % pct(base["win"], False))
    for v, name in E.VERSIONS.items():
        if v not in b["versions"]:
            o.append("<section class=version><h3>%s</h3><p class=soft>%s</p><p>New. Press Run backtest to test it.</p></section>"
                     % (name, ABOUT[v]))
            continue
        x = b["versions"][v]; a = x["all"]; label, cls = VERDICT[x["verdict"]]
        o.append("<section class=version><div class=head><h3>%s</h3><span class='verdict %s'>%s</span></div><p class=soft>%s</p>"
                 % (name, cls, label, ABOUT[v]))
        if not a["n"]:
            o.append("<p>%s</p></section>" % ("The data for this version could not be downloaded." if x["verdict"] == "none"
                                                  else "No past signals.")); continue
        o.append("<div class=gauge role=img aria-label='%s of signals gained 50%% or more; pass mark %s'><i style='width:%.1f%%'>"
                 "</i><b style='left:%.1f%%'></b></div>" % (pct(a["win"], False), pct(1.5 * base["win"], False),
                                                          100 * a["win"] / top, 150 * base["win"] / top))
        o.append("<p><strong>%s</strong> of %d signals gained 50%%+. <strong>%s</strong> fell 30%%+. "
                 "Average against the small-company index: %s.</p>"
                 % (pct(a["win"], False), a["n"], pct(a["loss"], False), tone(a["ex"])))
        o.append("<details><summary>%s details</summary><div class=wide><table><tr><th>Period<th>Signals<th>Up 50%%+<th>Down 30%%+"
                 "<th>Typical<th>Average<th>vs index</tr>" % name)
        rows = [("All years", a), ("Before " + b["split"], x["before"]), (b["split"] + " onward", x["after"]),
                ("Market rising", x["market"]["up"]), ("Market falling", x["market"]["down"]),
                ("Strong industry", x["industry"]["strong"]), ("Weak industry", x["industry"]["weak"])]
        if v == "4": rows.append(("Same breakouts without Quality", b["rest"]["all"]))
        o += [stat_row(*r) for r in rows]
        o.append("</table></div><div class=wide><table><tr><th>When to sell<th>Typical<th>Average<th>Worst 10%</tr>")
        for k, t in (("ret", "Hold 6 months"), ("trail", "25% below its peak"), ("fail", "Breakout fails by 7%")):
            z = x["exits"][k]
            o.append("<tr><td>%s<td>%s<td>%s<td>%s</tr>" % (t, tone(z["typical"]), tone(z["average"]), tone(z["bad"])))
        o.append("</table></div><p class=soft>These extra splits are for learning, not for the verdict. With small counts, "
                 "differences are often luck. %d recent signals are still too new to judge.</p></details></section>" % x["pending"])
    o.append("<h3 style='margin-top:26px'>For comparison</h3><div class=wide><table><tr><th>Group<th>Count<th>Up 50%+<th>Down 30%+"
             "<th>Typical<th>Average<th>vs index</tr>" + stat_row("Ordinary stocks", base) +
             stat_row("Any breakout", b["breakout"]["all"]) + "</table></div>")
    L = b["list"]
    o.append("<p class=soft>To pass, a version needs 30+ signals, a hit rate 1.5 times ordinary stocks, and a better average "
             "than the index, both before and after %s. Quality must also "
             "fall 30%% no more often than ordinary stocks. Each version's rules were set before its results. Even so, the best of "
             "four can win by luck, so watch the track record too. Only %s of %s delisted names could be matched, so results may look better "
             "than reality.</p><p><a href=/signals.csv>Download every past signal</a></p>"
             % (b["split"], format(L.get("dead_matched", 0), ","), format(L.get("dead_total", 0), ",")))
    return "".join(o)


def stat_row(name, r):
    if not r["n"]:
        return "<tr><td>%s<td>0<td>–<td>–<td>–<td>–<td>–</tr>" % e(name)
    return "<tr><td>%s<td>%s<td>%s<td>%s<td>%s<td>%s<td>%s</tr>" % (
        e(name), format(r["n"], ","), pct(r["win"], False), pct(r["loss"], False), tone(r["typical"]), tone(r["average"]), tone(r["ex"]))


def stock(r, hit):
    names = " + ".join(E.VERSIONS[v] for v in r["versions"])
    o = ["<div class='stock%s'><div class=head><h3>%s</h3><span class=verdict>%s</span></div><p>%s, $%.2f, $%.1f billion, "
         "sales %s on a year ago</p><ul>" % (" multi" if len(r["versions"]) > 1 else "", e(r["sym"]), e(names), e(r["name"]),
                                             r["now"], r["cap"] / 1e9, pct(r["growth"]))]
    if hit: o.append("<li>Broke out %s, %s since</li>" % (date(r["day"]), tone(r["since"])))
    elif r["off"] >= 0: o.append("<li>At its 52-week high, but without the volume or quiet stretch a breakout needs</li>")
    else: o.append("<li>%.1f%% below its 52-week high</li>" % (-100 * r["off"]))
    if r["jump"]: o.append("<li>Had a big up day on heavy volume</li>")
    for g in r["good"]: o.append("<li>%s, %s: %s</li>" % (e(g[0]), date(g[1]), link(g[3], g[2])))
    i = r["insiders"]
    if i["people"]:
        o.append("<li>%d insider%s bought $%s in 6 months%s</li>" % (i["people"], "" if i["people"] == 1 else "s",
                 format(round(i["total"]), ","), "" if i["buying"] else " (one director alone does not count)"
                 if i["people"] == 1 and i["total"] >= E.R["insider_solo"] else " (too little to count)"))
    z = r.get("quality")
    if z:
        o.append("<li>%s: margin %s against %s a year ago, priced at %.1f times sales</li>" % (
            "Passes Quality" if z["ok"] else "Misses Quality on " + e(", ".join(z["missing"])),
            pct(z["margin"], False), pct(z["before"], False), z["ps"]))
    if r.get("strong") is not None:
        o.append("<li>Its industry is %s the S&amp;P 500%s</li>" % ("beating" if r["strong"] else "trailing",
                 " (%s)" % e(r["ind"]) if r["ind"] else ""))
    if r.get("short") and r["short"].get("days"):
        o.append("<li>Short sellers would need about %.1f days of trading to exit (%s)</li>" % (float(r["short"]["days"]), e(r["short"]["date"])))
    for g in r.get("headlines", []): o.append("<li class=soft>Recent headline, %s: %s</li>" % (date(g[1]), link(g[3], g[2])))
    for g in r["bad"]: o.append("<li class=down>Red flag: %s, %s: %s</li>" % (e(g[0]), date(g[1]), link(g[3], g[2])))
    return "".join(o) + "</ul></div>"


def scan_part(s):
    if not s:
        return "<h2 id=matches>Matches</h2><p>Matches appear here after the first scan.</p>"
    o = ["<h2 id=matches>Matches</h2><p>Breakouts from the last 10 trading days, using prices through %s. Scan run %s.</p>"
         % (date(s["through"]), ago(s["when"]))]
    if s.get("market") is False:
        o.append("<p class=note>The S&amp;P 500 is below its 200-day average. Check how each version did under Market falling.</p>")
    if not s["news_ok"]:
        o.append("<p class='note bad'>Alpaca did not allow news downloads with these keys, so headlines are missing. Company announcements still work.</p>")
    o += [stock(r, True) for r in s["found"]] or ["<p>No matches right now. That is normal: all the signs rarely line up.</p>"]
    if s["other"]:
        o.append("<p class=soft>%d more broke out without a reason from any version, so they are not listed.</p>" % s["other"])
    o.append("<h2 id=watch>Watch list</h2><p>Strong companies within 5% of a breakout. Names beside each show which versions "
             "already have their reason.</p>")
    o += [stock(r, False) for r in s["watch"]] or ["<p>Nothing is close right now.</p>"]
    o.append("<h2 id=record>Track record</h2><p>Every match since you started, measured from the day it was first flagged.</p>")
    if s["track"]:
        for v, n in E.VERSIONS.items():
            x = [r for r in s["track"] if r["version"] == v and r["ret"] is not None]
            if x: o.append("<p>%s: %d match%s, average %s, small-company index %s over the same days</p>" % (
                n, len(x), "" if len(x) == 1 else "es", tone(sum(r["ret"] for r in x) / len(x)), tone(sum(r["iwm"] for r in x) / len(x))))
        o.append("<div class=wide><table><tr><th>Stock<th>Version<th>Flagged<th>Price then<th>Since<th>Index</tr>")
        for r in s["track"]:
            o.append("<tr><td>%s%s<td>%s<td>%s<td>$%.2f<td>%s<td>%s</tr>" % (e(r["sym"]), " (stopped trading)" if r.get("ended") else "",
                     E.VERSIONS[r["version"]], date(r["day"]), r["price"], tone(r["ret"]), tone(r.get("iwm"))))
        o.append("</table></div>")
    else:
        o.append("<p>No matches recorded yet.</p>")
    return "".join(o)


def home(form):
    c = E.db()
    try:
        b, s, job, stepped = (E.get(c, k) for k in ("backtest", "scan", "job", "step"))
    finally:
        c.close()
    busy, o = running(), []
    tok = "<input type=hidden name=form value='%s'>" % form
    o.append("<header><h1>Swing Scout</h1><form method=post action=/logout>%s<button class=link>Log out</button></form></header><main>"
             "<nav><a href=#score>Scoreboard</a><a href=#matches>Matches</a><a href=#watch>Watch list</a><a href=#record>Track record</a><a href=/jump>Before the jump</a></nav>" % tok)
    if busy:
        o.append("<div class=note role=status><strong>%s</strong><br>%s</div>" % (e(RUNNING.get((job or {}).get("name"), "Working")), e(stepped or "Starting")))
    elif job and job.get("error"):
        o.append("<div class='note bad'><strong>The last run stopped early</strong><br>%s</div>" % e(job["error"]))
    elif job and "end" not in job:
        o.append("<div class='note bad'><strong>The last run was interrupted</strong><br>Start it again to pick up where it left off.</div>")
    o.append("<form method=post action=/run class=row>%s" % tok)
    for k, t in JOBS.items():
        if k == "study": continue
        o.append("<button name=job value=%s%s%s>%s</button>" % (k, " class=main" if k == "full" else "",
                 " disabled" if busy or k != "full" and not b else "", t))
    o.append("</form><p class=soft>A scan also runs on its own every weekday evening. This site cannot place orders.</p>"
             "<h2 id=score>Scoreboard</h2>" + scoreboard(b) + scan_part(s) +
             "<p class=soft style='margin:44px 0'>These are leads to research, not buy signals or financial advice. Announcements are "
             "sorted by keywords, so read them yourself.</p></main>")
    return shell("".join(o), busy)


def jump(form):
    c = E.db()
    try:
        r, ready, job, stepped = E.get(c, "study"), E.get(c, "backtest"), E.get(c, "job"), E.get(c, "step")
    finally:
        c.close()
    busy = running()
    o = ["<header><h1>Before the jump</h1><a href=/>Swing Scout</a></header><main><p>What did stocks look like before they gained "
         "50% within 3 months, and was it any different from stocks that fell 30%?</p>"]
    if busy:
        o.append("<div class=note role=status><strong>%s</strong><br>%s</div>" % (e(RUNNING.get((job or {}).get("name"), "Working")), e(stepped or "Starting")))
    elif job and job.get("name") == "study" and job.get("error"):
        o.append("<div class='note bad'><strong>The study stopped</strong><br>%s</div>" % e(job["error"]))
    if not r:
        o.append("<h2>How it works</h2><ol><li>Find patterns in the years through 2021.</li><li>Narrow them to one using 2022 and 2023.</li>"
                 "<li>Test that one, once, on 2024 onward.</li></ol><p>To pass, a pattern must come before big runs 1.5 times as often as "
                 "normal, without more crashes than normal, and beat the small-company index. The study runs once and its result stands.</p>"
                 "<form method=post action=/run class=row><input type=hidden name=form value='%s'><button class=main name=job value=study%s>"
                 "Run the study</button></form>%s</main>" % (form, "" if ready and not busy else " disabled",
                 "" if ready else "<p class=soft>Finish Update everything on the main page first.</p>"))
        return shell("".join(o), busy)
    f, N = r["final"], r["normal"]
    if not f:
        o.append("<h2>Result: nothing held up</h2><p>%s of %s patterns looked good through 2021, and none of the best 20 held up in 2022 and 2023. "
                 "The final years were never used, so they are still a fair test for a future idea.</p>"
                 % (format(r["passed_find"], ","), format(r["patterns"], ",")))
    else:
        t = {"pass": "passed the final test", "fail": "failed the final test", "few": "too few signals to judge"}[f["verdict"]]
        o.append("<h2>Result: %s</h2><p><strong>%s</strong></p><div class=wide><table><tr><th>2024 onward<th>Signals<th>Ran 50%%+ first"
                 "<th>Fell 30%%+ first<th>Average vs index<th>Typical vs index</tr><tr><td>This pattern<td>%d<td>%s<td>%s<td>%s<td>%s</tr>"
                 "<tr><td>Ordinary stocks<td>%s<td>%s<td>%s<td>–<td>–</tr></table></div>"
                 % (t, e(f["pattern"]), f["n"], one(f["run"]), one(f["crash"]), tone(f["ex"]), tone(f["typical"]),
                    format(N["test"]["n"], ","), one(N["test"]["run"]), one(N["test"]["crash"])))
        if f["verdict"] == "pass":
            o.append("<p>It still needs a live track record before it means much.</p>")
    ev = r["events"]
    o.append("<h2>What came before</h2><p>Through 2021: %s big runs, %s crashes, and %s sudden spikes of 25%%+ within two days. Each clue covers about "
             "20%% of all stocks, so 20%% means it told us nothing. A useful clue is high before runs and low before crashes.</p>"
             % tuple(format(ev[k], ",") for k in ("run", "crash", "spike")))
    for when in ("Months", "Weeks", "Days"):
        rows = sorted((x for x in r["before"] if x["when"] == when), key=lambda x: x["crash"] - x["run"])
        o.append("<h3 style='margin-top:22px'>%s before</h3><div class=wide><table><tr><th>Clue<th>All stocks<th>Before runs<th>Before crashes"
                 "<th>Before spikes</tr>" % when)
        o += ["<tr><td>%s<td>%s<td>%s<td>%s<td>%s</tr>" % ((e(x["clue"]),) + tuple(pct(x[k], False) for k in ("all", "run", "crash", "spike"))) for x in rows]
        o.append("</table></div>")
    m = r.get("minutes") or {}
    have = [y for y, k in sorted(m.items()) if k > 0]
    o.append("<h3 style='margin-top:22px'>Hours before</h3><p>%s</p>" % (
        "Not studied yet. Your Alpaca keys do return minute prices for %s, so it is possible." % ", ".join(have) if have else
        "Not studied. Your Alpaca keys did not return minute prices for past years."))
    o.append("<h2>How the patterns were narrowed</h2><p>%s patterns tried, %s looked good through 2021, and %d of the best 20 held up in 2022 and 2023.</p>"
             % (format(r["patterns"], ","), format(r["passed_find"], ","), r["kept"]))
    if r["table"]:
        o.append("<div class=wide><table><tr><th>Best 20, compared with normal<th>Runs to 2021<th>Crashes to 2021<th>Runs 2022-23<th>Crashes 2022-23<th>Held up</tr>")
        for x in r["table"]:
            o.append("<tr><td>%s<td>%.1fx<td>%.1fx<td>%.1fx<td>%.1fx<td>%s</tr>" % (e(x["pattern"]), x["find"][1], x["find"][2],
                     x["narrow"][1], x["narrow"][2], "Yes" if x["ok"] else "No"))
        o.append("</table></div>")
    o.append("<p class=soft style='margin:44px 0'>%s samples, taken every 10 market days, ranked against other stocks on the same day. Missing delisted "
             "companies may hide some crashes. Research, not financial advice.</p></main>" % format(r["samples"], ","))
    return shell("".join(o), busy)


def one(x): return "%.1f%%" % (100 * x)


def login(msg=""):
    return shell("<div class=login><h1>Swing Scout</h1><form method=post action=/login><p><label for=p>Password</label></p>"
                 "<input id=p name=password type=password autocomplete=current-password autofocus required>"
                 "<button class=main>Log in</button></form>%s</div>" % ("<p class=down role=alert>%s</p>" % msg if msg else ""))


# ---------------------------------------------------------------- server
class Site(http.server.BaseHTTPRequestHandler):
    timeout, server_version, sys_version = 20, "SwingScout", ""

    def log_message(self, *a): pass

    def send(self, code, body=b"", kind="text/html; charset=utf-8", **headers):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        for k, v in {"Content-Type": kind, "Content-Length": len(body), "Cache-Control": "no-store",
                     "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                                "frame-ancestors 'none'; base-uri 'none'",
                     "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
                     **{k.replace("_", "-"): v for k, v in headers.items()}}.items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(body)

    def session(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            s = SESSIONS.get(v) if k == "swing" else None
            if s and s[0] > time.time():
                return v, s[1]
        return None, None

    def go(self, to="/", **h): self.send(303, Location=to, **h)

    def do_GET(self):
        path, (tok, form) = urllib.parse.urlsplit(self.path).path, self.session()
        if path not in ("/", "/jump", "/signals.csv"): return self.send(404, "Not found", "text/plain")
        if not tok: return self.send(200, login()) if path in ("/", "/jump") else self.go()
        if path == "/": return self.send(200, home(form))
        if path == "/jump": return self.send(200, jump(form))
        if not os.path.exists(E.SIGNALS): return self.send(404, "Run the backtest first.", "text/plain")
        with open(E.SIGNALS, "rb") as f:
            self.send(200, f.read(), "text/csv", Content_Disposition="attachment; filename=swing_signals.csv")

    def do_POST(self):
        try: n = int(self.headers.get("Content-Length") or 0)
        except ValueError: n = -1
        if not 0 <= n <= 4096: return self.send(413, "Too large", "text/plain")
        q = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode("utf-8", "replace")))
        origin = self.headers.get("Origin")
        if origin and origin != "null" and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host"):
            return self.send(403, "Wrong site", "text/plain")
        path, now = self.path, time.time()
        if path == "/login":
            FAILS[:] = [x for x in FAILS if now - x[0] < 900]
            # Behind the web server, it adds the real visitor's address as the last entry.
            ip = (self.headers.get("X-Forwarded-For") or "?").split(",")[-1].strip() if PROXY else self.client_address[0]
            if sum(x[1] == ip for x in FAILS) >= 6 or len(FAILS) >= 60:
                return self.send(429, login("Too many tries. Wait 15 minutes, then try again."))
            FAILS.append((now, ip))         # counted first, so parallel guesses cannot slip through
            if not password_ok(q.get("password", "")[:200]):
                return self.send(401, login("That password is not right."))
            FAILS[:] = [x for x in FAILS if x[1] != ip]
            for k in [k for k, s in list(SESSIONS.items()) if s[0] < now]: SESSIONS.pop(k, None)
            tok = secrets.token_urlsafe(32)
            SESSIONS[tok] = (now + 30 * 86400, secrets.token_urlsafe(24))
            return self.go(Set_Cookie="swing=%s; Path=/; Max-Age=2592000; HttpOnly; Secure; SameSite=Strict" % tok)
        tok, form = self.session()
        if not tok or not hmac.compare_digest(q.get("form", "").encode(), form.encode()):
            return self.send(403, login("Log in again to do that."))
        if path == "/logout":
            SESSIONS.pop(tok, None)
            return self.go(Set_Cookie="swing=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")
        if path == "/run" and q.get("job") in JOBS:
            if not running():
                p = subprocess.Popen([sys.executable, os.path.abspath(E.__file__), q["job"]])
                threading.Thread(target=p.wait, daemon=True).start()
                time.sleep(1.2)             # long enough for the job to show as running
            return self.go("/jump" if q["job"] == "study" else "/")
        self.send(404, "Not found", "text/plain")


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    ctx = None

    def finish_request(self, request, client_address):
        # The secure handshake happens in the visitor's own thread, so one slow visitor cannot block others.
        request.settimeout(20)
        if not self.ctx:
            return super().finish_request(request, client_address)
        with self.ctx.wrap_socket(request, server_side=True) as s:
            self.RequestHandlerClass(s, client_address, self)

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (OSError, ssl.SSLError)):
            super().handle_error(request, client_address)


def main():
    if sys.argv[1:] == ["password"]:
        return set_password()
    s = Server((PROXY or "0.0.0.0", PORT), Site)
    if not PROXY:
        s.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        s.ctx.load_cert_chain(CERT, KEY)
    s.serve_forever()


if __name__ == "__main__":
    main()
