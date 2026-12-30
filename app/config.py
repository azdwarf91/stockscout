"""All settings come from environment variables (the .env file on the server)."""
import os


def _f(name, default):
    v = os.environ.get(name, "").strip()
    return float(v) if v else default


def _i(name, default):
    v = os.environ.get(name, "").strip()
    return int(v) if v else default


def _s(name, default=""):
    return os.environ.get(name, default).strip()


# --- Keys ---
ALPACA_KEY_ID = _s("ALPACA_KEY_ID")
ALPACA_SECRET_KEY = _s("ALPACA_SECRET_KEY")
FINNHUB_API_KEY = _s("FINNHUB_API_KEY")
ANTHROPIC_API_KEY = _s("ANTHROPIC_API_KEY")

# --- Endpoints ---
ALPACA_DATA_URL = _s("ALPACA_DATA_URL", "https://data.alpaca.markets")
# Paper keys use the paper trading host for clock/assets. Nothing here ever places orders.
ALPACA_TRADING_URL = _s("ALPACA_TRADING_URL", "https://paper-api.alpaca.markets")
FINNHUB_URL = "https://finnhub.io/api/v1"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

# --- Website ---
SITE_USER = _s("SITE_USER", "me")
SITE_PASSWORD = _s("SITE_PASSWORD")

# --- Schedule ---
SCAN_MINUTES = _i("SCAN_MINUTES", 15)            # quant re-rank while market is open
# Cost saving: the AI top 10 is written once a day, right before the morning review (only that run
# can lead to a trade). Set AI_DAILY_ONLY=false to refresh every AI_REFRESH_MINUTES again.
AI_DAILY_ONLY = _s("AI_DAILY_ONLY", "true").lower() in ("1", "true", "yes")
# Monthly AI spending cap in dollars (0 = none). Near it, only calls that can lead to a trade run.
AI_BUDGET_MONTH = _f("AI_BUDGET_MONTH", 2.5)
# The cap only counts spending from this date on (the cost cuts went live Dec 18, 2026; spending
# before that would otherwise use up December's cap on day one).
AI_BUDGET_FROM = os.environ.get("AI_BUDGET_FROM") or "2026-12-19"
# The morning review only runs when it can decide something, but at least every this many market days.
REVIEW_EVERY_DAYS = _i("REVIEW_EVERY_DAYS", 3)
# Position review: a holding gets Claude's review only when something changed (moved this many ATRs
# since its last review, near its stop or watch level, new headlines, earnings soon), or at least
# every POSITION_REVIEW_EVERY_DAYS market days. Stops and watch levels are checked every 15 min anyway.
POSITION_REVIEW_MOVE_ATR = _f("POSITION_REVIEW_MOVE_ATR", 1.0)
POSITION_REVIEW_EVERY_DAYS = _i("POSITION_REVIEW_EVERY_DAYS", 3)
# Swaps: holdings younger than this many days aren't compared (no AI call)
SWAP_MIN_DAYS_HELD = _i("SWAP_MIN_DAYS_HELD", 3)
AI_REFRESH_MINUTES = _i("AI_REFRESH_MINUTES", 180)  # AI top-10 write-ups while open (~3 a day)
AI_MAX_CALLS_PER_DAY = _i("AI_MAX_CALLS_PER_DAY", 4)
ANTHROPIC_MODEL = _s("ANTHROPIC_MODEL", "claude-sonnet-5-5")

# --- Junk filter ---
# Trade-plan guardrails applied to every AI plan and checked in the order preview
MIN_REWARD_RISK = _f("MIN_REWARD_RISK", 1.8)   # at the actual buy price (top of the buy zone)
MIN_STOP_ATR = _f("MIN_STOP_ATR", 1.5)         # stop at least this many average daily ranges below the buy price
MIN_PRICE = _f("MIN_PRICE", 5.0)
MIN_DOLLAR_VOLUME = _f("MIN_DOLLAR_VOLUME", 20_000_000)   # 20-day average
# Skip the most volatile stocks (by ATR as % of price) when picking: the most volatile 20% produced
# far fewer steady winners in the 6-year pattern study (17% vs 28%), in both older and newer years.
# 0.8 keeps the calmest 80%; 1.0 turns it off. Since 2026-12-30.
VOL_CUT_PCT = _f("VOL_CUT_PCT", 0.8)
MIN_MARKET_CAP_M = _f("MIN_MARKET_CAP_M", 1000)           # in $ millions
ALLOWED_TYPES = [t.strip() for t in _s("ALLOWED_TYPES", "Common Stock,REIT").split(",") if t.strip()]
ALLOWED_EXCHANGES = {"NYSE", "NASDAQ", "AMEX", "ARCA", "BATS"}
MAX_PER_SECTOR = _i("MAX_PER_SECTOR", 3)

# --- Sizes ---
TOP_N = 10
SHORTLIST_N = _i("SHORTLIST_N", 25)   # how many quant leaders the AI reviews

DATA_DIR = _s("DATA_DIR", "/data")

# --- Top Pick (deep review, one stock to buy) ---
TOP_PICK_MODEL = _s("TOP_PICK_MODEL", "claude-opus-5-5")
# From this date the morning Buy plan review uses this model instead (cost: about half). December's
# calls are Opus, January's Sonnet, so the track record can compare the two. Format "YYYY-MM-DD:model";
# empty to keep TOP_PICK_MODEL.
REVIEW_MODEL_SWITCH = os.environ.get("REVIEW_MODEL_SWITCH", "2027-01-01:claude-sonnet-5-5")


def review_model(today=None):
    import datetime as _dt
    try:
        day, model = REVIEW_MODEL_SWITCH.split(":", 1)
        today = today or _dt.date.today()
        if model and today >= _dt.date.fromisoformat(day):
            return model
    except ValueError:
        pass
    return TOP_PICK_MODEL
TOP_PICK_TIMES_ET = [t.strip() for t in _s("TOP_PICK_TIMES_ET", "10:30").split(",") if t.strip()]  # 7:30am PT
TOP_PICK_MAX_PER_DAY = _i("TOP_PICK_MAX_PER_DAY", 4)   # plan reviews per day (scheduled + button)
TOP_PICK_WEB_SEARCH = _s("TOP_PICK_WEB_SEARCH", "true").lower() in ("1", "true", "yes")
WEB_SEARCH_MAX_USES = _i("WEB_SEARCH_MAX_USES", 3)
WEB_SEARCH_TOOL = _s("WEB_SEARCH_TOOL", "web_search_20250305")
# SEC asks automated tools to identify themselves with a contact email
SEC_USER_AGENT = _s("SEC_USER_AGENT", "StockScout personal research tool stockscout@example.com")

# --- Trading (orders are placed only when you click) ---
TRADING_ENABLED = _s("TRADING_ENABLED", "true").lower() in ("1", "true", "yes")
TRADING_PIN = _s("TRADING_PIN")          # if set, required to place/change/cancel orders
TRADING_MODE = "paper" if "paper" in ALPACA_TRADING_URL else "LIVE"
# Place Claude-reviewed buys (BUY NOW, or WAIT with a pullback price) automatically after each plan
# review. Paper accounts only unless AUTO_BUY_LIVE is also set. Each order is re-checked first.
# Idle cash is parked in an S&P 500 fund instead of sitting in cash; sold as needed to pay for buys.
CORE_ETF = _s("CORE_ETF", "SPY").upper()
CORE_ENABLED = _s("CORE_ENABLED", "true").lower() in ("1", "true", "yes")
CORE_MIN_TRADE = float(os.environ.get("CORE_MIN_TRADE") or 20)
# Extra yardsticks on the scorecard besides the S&P 500
BENCHMARKS = [b.strip().upper() for b in _s("BENCHMARKS", "MTUM,IWM").split(",") if b.strip()]
# Pullback orders are "armed" (held by Stock Scout, cash stays in the core fund) and only sent to
# Alpaca once the price is within ARM_PCT of the limit; a sent order that drifts DISARM_PCT above
# its limit is pulled back and re-armed, freeing its cash again.
ARM_ORDERS = _s("ARM_ORDERS", "true").lower() in ("1", "true", "yes")
ARM_PCT = float(os.environ.get("ARM_PCT") or 2.0)
DISARM_PCT = float(os.environ.get("DISARM_PCT") or 4.0)
# an armed order whose price has fallen more than HOLD_PCT below its limit is not sent blindly: it waits
# for the next morning review (bad news?). At or below its stop it is canceled.
HOLD_PCT = float(os.environ.get("HOLD_PCT") or 3.0)
# Armed (not yet sent) pullback orders don't reserve risk room or cash: far-off orders shouldn't block
# new buys. Room is checked when an order is about to be sent; if there's none, it waits its turn.
ARMED_RESERVE = _s("ARMED_RESERVE", "false").lower() in ("1", "true", "yes")
# Pullback orders last at most this many market days, then get re-decided with fresh prices and news.
PULLBACK_MAX_DAYS = int(os.environ.get("PULLBACK_MAX_DAYS") or 3)
# Cancel a pullback order whose stock is this many daily ranges (ATR) above its limit with
# STALE_DAYS_LEFT market days or less to go: it almost never fills.
STALE_ATR = float(os.environ.get("STALE_ATR") or 2.0)
STALE_DAYS_LEFT = int(os.environ.get("STALE_DAYS_LEFT") or 2)
AUTO_BUY = _s("AUTO_BUY", "true").lower() in ("1", "true", "yes")
AUTO_BUY_LIVE = _s("AUTO_BUY_LIVE", "false").lower() in ("1", "true", "yes")
AUTO_BUY_MAX_PER_DAY = int(os.environ.get("AUTO_BUY_MAX_PER_DAY") or 3)
# Swaps Claude recommends in the daily holdings comparison are carried out automatically (sell the
# holding, then buy the replacement the same way the Buy plan would). Paper only unless AUTO_BUY_LIVE.
AUTO_SWAP = _s("AUTO_SWAP", "true").lower() in ("1", "true", "yes")
AUTO_SWAP_MAX_PER_DAY = int(os.environ.get("AUTO_SWAP_MAX_PER_DAY") or 1)
BIG_ORDER_WARN_PCT = _f("BIG_ORDER_WARN_PCT", 25)   # warn (not block) above this % of buying power

# --- Exit manager ---
EXIT_MANAGER_ENABLED = _s("EXIT_MANAGER_ENABLED", "true").lower() in ("1", "true", "yes")
POSITION_REVIEW_ENABLED = _s("POSITION_REVIEW_ENABLED", "true").lower() in ("1", "true", "yes")
POSITION_REVIEW_TIME_ET = _s("POSITION_REVIEW_TIME_ET", "15:00")      # 12:00pm PT, an hour before the close
# Early review: if a holding is down this much on the day (after the first 15 minutes), Claude
# reviews positions right away instead of waiting for the afternoon (once a day)
EARLY_REVIEW_DROP_PCT = _f("EARLY_REVIEW_DROP_PCT", 5.0)
# Move the stop to the buy price at +1R? "off" (default: the 6-year backtest showed it shook out
# winners: 13-15% of trades ended at breakeven, lower results in every test), "close" (only after a
# daily close above +1R) or "intraday" (the old rule).
BREAKEVEN_MODE = _s("BREAKEVEN_MODE", "off").lower()
# Cost savings when nothing new fits the account (cash or risk room used up):
# the morning review only checks waiting pullback orders, with a cheaper model and fewer searches,
# and the AI top 10 refreshes once a day instead of every AI_REFRESH_MINUTES.
LIGHT_REVIEW_MODEL = _s("LIGHT_REVIEW_MODEL", "claude-sonnet-5-5")
LIGHT_REVIEW_SEARCHES = int(_f("LIGHT_REVIEW_SEARCHES", 2))
SAVE_WHEN_FULL = _s("SAVE_WHEN_FULL", "true").lower() in ("1", "true", "yes")
POSITION_REVIEW_MODEL = _s("POSITION_REVIEW_MODEL", "claude-sonnet-5-5")
SWAP_REVIEW_ENABLED = _s("SWAP_REVIEW_ENABLED", "true").lower() in ("1", "true", "yes")
SWAP_REVIEW_MODEL = _s("SWAP_REVIEW_MODEL", "claude-sonnet-5-5")
AI_AFTER_CLOSE = _s("AI_AFTER_CLOSE", "false").lower() in ("1", "true", "yes")   # extra write-up after the close

# --- Alerts (ntfy.sh: phone push + optional email forwarding) ---
NTFY_URL = _s("NTFY_URL", "https://ntfy.sh")
NTFY_TOPIC = _s("NTFY_TOPIC")
NTFY_TOKEN = _s("NTFY_TOKEN")            # free ntfy.sh account token (tk_...): needed for email copies            # blank -> a private random topic is created and shown on the page
ALERT_EMAIL = _s("ALERT_EMAIL")
ALERTS_ENABLED = _s("ALERTS_ENABLED", "true").lower() in ("1", "true", "yes")
SITE_DOMAIN = _s("SITE_DOMAIN")

# --- Scorecard ---
AI_COST_BEFORE = float(os.environ.get("AI_COST_BEFORE") or 0)   # API spend before cost tracking began (Console)
SCORECARD_START = _s("SCORECARD_START")   # YYYY-MM-DD; blank = date of the first fill

# --- Position sizing (suggestions only) ---
RISK_PER_TRADE_PCT = _f("RISK_PER_TRADE_PCT", 2)      # % of the account to lose if the stop is hit
MAX_POSITION_PCT = _f("MAX_POSITION_PCT", 35)         # most of the account in one stock
MAX_TOTAL_RISK_PCT = _f("MAX_TOTAL_RISK_PCT", 6)      # all open stops together
CASH_RESERVE_PCT = _f("CASH_RESERVE_PCT", 10)         # keep this much cash free
MAX_SECTOR_PCT = _f("MAX_SECTOR_PCT", 50)             # most of the account in one industry
MIN_POSITION_PCT = _f("MIN_POSITION_PCT", 5)          # buy plan skips positions smaller than this
# Buy plan: fill the total risk budget (each stock up to RISK_PER_TRADE_PCT) instead of shrinking
# every position by conviction/market. false = the cautious, shrunk sizes.
FILL_RISK_BUDGET = _s("FILL_RISK_BUDGET", "true").lower() in ("1", "true", "yes")
# No new buy suggestions while the S&P 500 is in a downtrend (6-year backtest: buys made in
# downtrend weeks averaged -0.24R, the worst result of any market condition)
PAUSE_BUYS_IN_DOWNTREND = _s("PAUSE_BUYS_IN_DOWNTREND", "true").lower() in ("1", "true", "yes")
