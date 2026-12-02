"""Phone (and email) alerts through ntfy.sh.

Digital Ocean blocks outgoing email ports, so alerts go out over HTTPS to ntfy, which pushes them
to the ntfy phone app and can forward a copy by email."""
import base64
import datetime as dt
import logging
import os
import secrets
import threading
import time

import requests

from . import config

log = logging.getLogger("alerts")
_lock = threading.Lock()
_recent_errors = {}
SENT = []          # tests read this; also the last few alerts shown on the page


def topic():
    if config.NTFY_TOPIC:
        return config.NTFY_TOPIC
    path = os.path.join(config.DATA_DIR, "ntfy_topic.txt")
    with _lock:
        try:
            with open(path) as fh:
                t = fh.read().strip()
                if t:
                    return t
        except OSError:
            pass
        t = "stockscout-" + secrets.token_hex(8)     # unguessable: anyone with the name can read it
        with open(path, "w") as fh:
            fh.write(t)
        return t


def send(title, message, priority="default", tags=None, email=False, transport=None):
    """Send one alert. Never raises: alerts must not break trading."""
    rec = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "title": title,
           "message": message, "email": bool(email and config.ALERT_EMAIL)}
    SENT.append(rec)
    del SENT[:-30]
    if not config.ALERTS_ENABLED:
        return False
    headers = {"Title": title if title.isascii() else
               "=?UTF-8?B?" + base64.b64encode(title.encode()).decode() + "?=",
               "Priority": priority}
    if tags:
        headers["Tags"] = ",".join(tags)
    if config.SITE_DOMAIN:
        headers["Click"] = f"https://{config.SITE_DOMAIN}"
    if email and config.ALERT_EMAIL:
        headers["Email"] = config.ALERT_EMAIL
    post = transport or requests.post
    try:
        r = post(f"{config.NTFY_URL}/{topic()}", data=message.encode("utf-8"), headers=headers, timeout=10)
        if getattr(r, "status_code", 200) >= 400:
            log.warning("ntfy %s: %s", r.status_code, getattr(r, "text", "")[:200])
            if email and r.status_code == 429:
                # email quota used up: still deliver the phone push
                headers.pop("Email", None)
                post(f"{config.NTFY_URL}/{topic()}", data=message.encode("utf-8"), headers=headers, timeout=10)
            return False
        return True
    except Exception as e:
        log.warning("alert failed: %s", e)
        return False


def error(where, msg):
    """Problems: at most one alert per kind of problem per hour."""
    now = time.time()
    if now - _recent_errors.get(where, 0) < 3600:
        return
    _recent_errors[where] = now
    send(f"Stock Scout problem: {where}", msg[:300], priority="high", tags=["warning"])


def money(x):
    return f"${x:,.2f}"


# ------------------------------------------------------------------ fills
def describe_fill(f, order, reason):
    side, sym = f["side"], f["symbol"]
    qty, price = float(f["qty"]), float(f["price"])
    if side == "buy":
        return (f"Bought {qty:g} {sym} @ {money(price)}", f"Buy filled: {qty:g} shares of {sym} at {money(price)} "
                f"({money(qty * price)}). Stop and target are now active.", ["white_check_mark"], False, "default")
    kind = (order or {}).get("type")
    titles = {"stop": ("Stop hit", ["octagonal_sign"]), "stop_limit": ("Stop hit", ["octagonal_sign"]),
              "limit": ("Target hit", ["dart"]), "market": ("Sold", ["outbox_tray"])}
    t, tags = titles.get(kind, ("Sold", ["outbox_tray"]))
    if reason:
        t = reason
    return (f"{t}: sold {qty:g} {sym} @ {money(price)}", f"{t}: sold {qty:g} shares of {sym} at {money(price)} "
            f"({money(qty * price)}).", tags, True, "high")
