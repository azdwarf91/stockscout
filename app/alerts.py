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


STATUS = {"email_error": None, "last_error": None}


def send(title, message, priority="default", tags=None, email=False, transport=None):
    """Send one alert. Never raises: alerts must not break trading. If the email copy is refused,
    the phone notification is sent anyway."""
    want_email = bool(email and config.ALERT_EMAIL and not STATUS.get("email_off"))
    rec = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "title": title,
           "message": message, "email": want_email}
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
    if config.NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {config.NTFY_TOKEN}"
    if want_email:
        headers["Email"] = config.ALERT_EMAIL
    post = transport or requests.post
    url = f"{config.NTFY_URL}/{topic()}"
    try:
        r = post(url, data=message.encode("utf-8"), headers=headers, timeout=10)
        code = getattr(r, "status_code", 200)
        if code >= 400 and "Email" in headers:
            err = _err_text(r)
            log.warning("ntfy email refused (%s): %s; sending phone alert only", code, err)
            STATUS["email_error"] = err
            if code != 429:                      # not just today's quota: stop trying until restart
                STATUS["email_off"] = True
            rec["email"] = False
            headers.pop("Email")
            r = post(url, data=message.encode("utf-8"), headers=headers, timeout=10)
            code = getattr(r, "status_code", 200)
        if code >= 400:
            STATUS["last_error"] = f"ntfy {code}: {_err_text(r)}"
            log.warning("%s", STATUS["last_error"])
            return False
        if rec["email"]:
            STATUS["email_error"] = None
        STATUS["last_error"] = None
        return True
    except Exception as e:
        STATUS["last_error"] = str(e)
        log.warning("alert failed: %s", e)
        return False


def _err_text(r):
    try:
        return r.json().get("error") or r.text[:200]
    except Exception:
        return (getattr(r, "text", "") or "")[:200]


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
