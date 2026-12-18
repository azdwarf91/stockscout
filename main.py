"""Web server: password-protected page + JSON state."""
import base64
import contextlib
import logging
import os
import secrets

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from . import alerts, compare, config, exits, sizing, swaps, trading
from .clients import BrokerError
from .engine import Engine

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

STATIC = os.path.join(os.path.dirname(__file__), "static")
engine = Engine()


def _authorized(request):
    if not config.SITE_PASSWORD:
        return True
    h = request.headers.get("authorization", "")
    if not h.startswith("Basic "):
        return False
    try:
        user, _, pw = base64.b64decode(h[6:]).decode().partition(":")
    except Exception:
        return False
    return secrets.compare_digest(user, config.SITE_USER) and \
        secrets.compare_digest(pw, config.SITE_PASSWORD)


def _deny():
    return Response("Login required", status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="Stock Scout"'})


async def index(request):
    if not _authorized(request):
        return _deny()
    return FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-store"})


async def state(request):
    if not _authorized(request):
        return _deny()
    return JSONResponse(engine.get_state(), headers={"Cache-Control": "no-store"})


async def reanalyze(request):
    if not _authorized(request):
        return _deny()
    engine.force_ai = True
    engine._status(ai_queued=True)
    return JSONResponse({"ok": True, "msg": "Re-analysis queued; it takes 2-4 minutes."})


async def rerun_top_pick(request):
    if not _authorized(request):
        return _deny()
    engine.force_top_pick = True
    engine._status(top_pick_queued=True)
    return JSONResponse({"ok": True, "msg": "Top Pick review queued; it takes 2-5 minutes."})


# ---------------------------------------------------------------- trading API
def _pin_ok(body):
    return not config.TRADING_PIN or secrets.compare_digest(str(body.get("pin") or ""), config.TRADING_PIN)


async def _trade_call(request, fn, need_pin=True):
    if not _authorized(request):
        return _deny()
    if not config.TRADING_ENABLED:
        return JSONResponse({"ok": False, "error": "Trading is turned off (TRADING_ENABLED=false)."}, 403)
    body = {}
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        if need_pin and not _pin_ok(body):
            return JSONResponse({"ok": False, "error": "Wrong trading PIN.", "pin_required": True}, 403)
    try:
        return JSONResponse(await run_in_threadpool(fn, body))
    except BrokerError as e:
        return JSONResponse({"ok": False, "error": str(e)}, 400)
    except Exception as e:  # keep the page working, show the problem
        logging.getLogger("trading").exception("trade call failed")
        return JSONResponse({"ok": False, "error": f"Unexpected error: {e}"}, 500)


def _portfolio(_):
    pf = trading.portfolio(engine.alpaca)
    recs = exits.load()
    for p in pf["positions"]:
        r = recs.get(p["symbol"], {})
        p["auto"] = r.get("auto", True)
        p["R"] = r.get("R")
        p["gain_R"] = (p["price"] - p["avg"]) / r["R"] if r.get("R") else None
        p["initial_stop"] = r.get("initial_stop")
        p["flags"] = r.get("flags") or []
        p["note"] = r.get("last_note")
        p["thesis"] = (r.get("plan_at_buy") or {}).get("thesis")
    st = engine.get_state()["status"]
    pf["manager"] = {"enabled": config.EXIT_MANAGER_ENABLED, "review_enabled": config.POSITION_REVIEW_ENABLED
                     and bool(config.ANTHROPIC_API_KEY), "review_time_et": config.POSITION_REVIEW_TIME_ET,
                     "last_check": st.get("last_exit_check"), "last_review": st.get("last_review"),
                     "review_running": st.get("review_running"), "swaps_running": st.get("swaps_running"),
                     "review_queued": st.get("review_queued"), "swaps_queued": st.get("swaps_queued"),
                     "swaps_enabled": config.SWAP_REVIEW_ENABLED and bool(config.ANTHROPIC_API_KEY)}
    em = config.ALERT_EMAIL
    pf["alerts"] = {"enabled": config.ALERTS_ENABLED, "topic": alerts.topic(),
                    "email": (em[:2] + "***" + em[em.index("@"):]) if "@" in em else None,
                    "recent": alerts.SENT[-5:], "email_error": alerts.STATUS.get("email_error"),
                    "token": bool(config.NTFY_TOKEN)}
    try:
        pf["sizes"] = sizing.suggest_all(pf, engine.get_state(), engine.profiles)
        pf["buy_plan"] = sizing.buy_plan(pf, engine.get_state(), engine.profiles)
    except Exception as e:
        logging.getLogger("sizing").exception("sizing failed")
        pf["sizes"] = {"error": str(e)}
    sw = engine.get_state().get("swaps") or {}
    pf["swaps"] = {k: sw.get(k) for k in ("at", "summary", "model")}
    pf["swaps"]["plans"] = {h["symbol"]: h.get("swap_plan") for h in sw.get("holdings") or []
                            if h.get("verdict") == "swap" and h.get("swap_plan")}
    try:
        pf["compare"] = compare.build(engine, pf["positions"])
    except Exception as e:
        logging.getLogger("compare").exception("compare failed")
        pf["compare"] = []
        pf["compare_error"] = str(e)
    return pf


async def t_portfolio(request):
    return await _trade_call(request, _portfolio, need_pin=False)


def _place(b):
    sym = str(b.get("symbol", "")).upper()
    ctx = engine.trade_context(sym)
    res = trading.place(engine.alpaca, b, ctx)
    exits.remember_plan(sym, ctx)
    return res


async def t_auto(request):
    return await _trade_call(request, lambda b: exits.set_auto(str(b["symbol"]).upper(), b.get("on", True)))


async def t_swapcheck(request):
    def go(_):
        engine.force_swaps = True
        engine.force_swaps_manual = True
        engine._status(swaps_queued=True)
        return {"ok": True}
    return await _trade_call(request, go)


def _swap_sell(b):
    """Step 1 of a swap: sell the holding, wait briefly for the fill, report buying power."""
    sym = str(b["symbol"]).upper()
    is_open = bool(engine.alpaca.clock().get("is_open"))
    res = trading.sell_now(engine.alpaca, sym)
    trading.log_event("swap_sell", sym, {"to": b.get("to")}, result="sold to swap into " + str(b.get("to")))
    import time
    sold = False
    for _ in range(15):
        if not any(p["symbol"] == sym for p in engine.alpaca.positions()):
            sold = True
            break
        time.sleep(1)
    acct = engine.alpaca.account()
    return {"ok": True, "sold": sold, "market_open": is_open, "order": res.get("order"),
            "buying_power": float(acct.get("buying_power") or 0), "cash": float(acct.get("cash") or 0)}


async def t_swap(request):
    return await _trade_call(request, _swap_sell)


async def t_review(request):
    def go(_):
        if not (engine.clock or {}).get("is_open"):
            return {"ok": False, "error": "The market is closed. After-hours prices come from a few thin trades and "
                    "can be well off the real closing price, and any change would wait for the open anyway. "
                    "The next review runs automatically at midday on the next market day."}
        engine.force_review = True
        engine._status(review_queued=True)
        return {"ok": True, "msg": "Position review queued; it takes about a minute."}
    return await _trade_call(request, go)


async def t_preview(request):
    return await _trade_call(request, lambda b: trading.preview(
        engine.alpaca, b, engine.trade_context(str(b.get("symbol", "")).upper())), need_pin=False)


async def t_place(request):
    return await _trade_call(request, _place)


async def t_quote(request):
    sym = request.query_params.get("symbol", "").upper()
    return await _trade_call(request, lambda b: {"quote": engine.alpaca.live_quote(sym)}, need_pin=False)


async def t_cancel(request):
    return await _trade_call(request, lambda b: trading.cancel(engine.alpaca, b["order_id"]))


async def t_exits(request):
    return await _trade_call(request, lambda b: trading.edit_exits(
        engine.alpaca, b["symbol"], b.get("stop"), b.get("stop_limit") if b.get("use_stop_limit") else None,
        b.get("target")))


async def t_sell(request):
    return await _trade_call(request, lambda b: trading.sell_now(engine.alpaca, b["symbol"]))


def _size_one(b):
    sym = str(b.get("symbol", "")).upper()
    ctx = engine.trade_context(sym)
    pf = trading.portfolio(engine.alpaca)
    snap = sizing.account_snapshot(pf)
    sectors = {p["symbol"]: (engine.profiles.get(p["symbol"]) or {}).get("sector") for p in pf["positions"]}
    from .exits import horizon_days
    cand = {"symbol": sym, "entry": trading._num(b.get("limit")), "stop": trading._num(b.get("stop")),
            "conviction": ctx.get("conviction"), "top_pick": ctx.get("top_pick"), "earnings": ctx.get("earnings"),
            "horizon_days": horizon_days(ctx.get("horizon")), "sector": ctx.get("sector"),
            "reviewed": ctx.get("reviewed", False)}
    res = sizing.suggest(snap, cand, (ctx.get("regime") or {}).get("level"), sectors)
    res["open_risk"] = snap["open_risk"]
    return res


async def t_size(request):
    return await _trade_call(request, _size_one, need_pin=False)


async def t_scorecard(request):
    return await _trade_call(request, lambda b: engine.scorecard(), need_pin=False)


async def t_test_alert(request):
    def go(_):
        ok = alerts.send("Stock Scout test alert", "If you can read this, phone alerts work."
                         + (" A copy was sent to your email." if config.ALERT_EMAIL else ""),
                         tags=["bell"], email=True)
        return {"ok": ok, "topic": alerts.topic(), "email_sent": bool(ok and alerts.SENT and alerts.SENT[-1]["email"]),
                "email_error": alerts.STATUS.get("email_error"), "error": None if ok else alerts.STATUS.get("last_error")}
    return await _trade_call(request, go)


async def backtest_report(request):
    if not _authorized(request):
        return _deny()
    path = os.path.join(config.DATA_DIR, "backtest", "report.html")
    if not os.path.exists(path):
        return PlainTextResponse("No backtest yet. In the droplet console run:\n"
                                 "cd /root/stockscout && docker compose exec app python -m app.backtest")
    return FileResponse(path, headers={"Cache-Control": "no-store"})


async def health(request):
    return PlainTextResponse("ok")


@contextlib.asynccontextmanager
async def lifespan(app):
    engine.start()
    yield


app = Starlette(routes=[Route("/", index), Route("/api/state", state),
                        Route("/api/reanalyze", reanalyze, methods=["POST"]),
                        Route("/api/toppick", rerun_top_pick, methods=["POST"]),
                        Route("/api/trade/portfolio", t_portfolio),
                        Route("/api/trade/quote", t_quote),
                        Route("/api/trade/preview", t_preview, methods=["POST"]),
                        Route("/api/trade/place", t_place, methods=["POST"]),
                        Route("/api/trade/cancel", t_cancel, methods=["POST"]),
                        Route("/api/trade/exits", t_exits, methods=["POST"]),
                        Route("/api/trade/sell", t_sell, methods=["POST"]),
                        Route("/api/trade/auto", t_auto, methods=["POST"]),
                        Route("/api/trade/review", t_review, methods=["POST"]),
                        Route("/api/trade/swapcheck", t_swapcheck, methods=["POST"]),
                        Route("/api/trade/swap", t_swap, methods=["POST"]),
                        Route("/api/trade/scorecard", t_scorecard),
                        Route("/api/trade/size", t_size, methods=["POST"]),
                        Route("/api/alerts/test", t_test_alert, methods=["POST"]),
                        Route("/backtest", backtest_report),
                        Route("/healthz", health)],
                lifespan=lifespan)
