# Stock Scout

A private website that ranks the top 10 US stocks to consider buying, with a reason, buy zone,
stop, and target for each. It refreshes itself every 15 minutes while the market is open.

- **Data:** Alpaca free plan (full-market prices, 15-minute delayed), Finnhub free plan
  (company profiles, fundamentals, news, analyst ratings, earnings dates), Alpaca news as a backup.
- **AI:** Claude reads the screen's top 25 and writes the top 10 with reasons (every 60 min, capped per day).
- **Cost:** about $6/month for the droplet, plus a few dollars a month of Anthropic API usage
  (capped by `AI_MAX_CALLS_PER_DAY` and the spend limit you set in the Anthropic console).

---

## Deploy (about 15 minutes)

You need: the droplet's **IP address**, its **root password** (or SSH key), and your
**Alpaca**, **Finnhub**, and **Anthropic** keys.

On a Mac, use the **Terminal** app. On Windows, use **PowerShell**. Replace `YOUR_IP` with your droplet's IP.

### 1. Copy the code to the droplet
Open a terminal in the folder where you downloaded `stockscout.zip`, then run:
```bash
scp stockscout.zip root@YOUR_IP:/root/
```
Type `yes` if asked about the fingerprint, then enter the droplet password.

### 2. Log in to the droplet
```bash
ssh root@YOUR_IP
```

### 3. Unpack and create your settings file
```bash
apt-get update && apt-get install -y unzip
unzip stockscout.zip && cd stockscout
cp .env.example .env
nano .env
```
Fill in:
- `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`, `FINNHUB_API_KEY`, `ANTHROPIC_API_KEY`
- `SITE_PASSWORD`: the password you'll use to open the site
- `SITE_DOMAIN`: your IP with dashes plus `.sslip.io`. For example, `164.90.12.34` becomes `164-90-12-34.sslip.io`

Save with **Ctrl+O**, **Enter**, then exit with **Ctrl+X**.

### 4. Open the web ports and start it
```bash
ufw allow 80 && ufw allow 443
docker compose up -d --build
```

### 5. Open the site
Go to `https://YOUR-IP-WITH-DASHES.sslip.io` and log in with `SITE_USER` (default `me`) and your password.

**First run:** the site loads a year of daily prices for every US stock (about 3 minutes), then
company profiles from Finnhub. The free plan allows about 55 per minute, so the profiles take
**about 30–40 minutes** the first time. The page shows progress and fills in as data arrives.
AI write-ups start once this finishes. After that, restarts are quick because everything is saved in `./data`.

To watch it work:
```bash
docker compose logs -f app      # Ctrl+C to stop watching (the app keeps running)
```

---

## Everyday commands (run inside `/root/stockscout`)

| What | Command |
|---|---|
| See logs | `docker compose logs -f app` |
| Change a setting | `nano .env` then `docker compose up -d` |
| Restart | `docker compose restart app` |
| Stop everything | `docker compose down` |
| Install a new version of the code | upload the new zip, `unzip -o stockscout.zip`, `cd stockscout`, `docker compose up -d --build` |

---

## How the ranking works

1. **Junk filter:** NYSE/Nasdaq/AMEX common stocks and REITs only (no ETFs, warrants, units, OTC).
   Price at least $5, 20-day average dollar volume at least $20M, market cap at least $1B.
2. **Quant screen (0–100)**, built for holding days to months:
   - momentum: 3- and 6-month return, skipping the last week (30 pts)
   - 1-month strength (10)
   - trend: above the 50-day average, 50-day above the 200-day, 50-day rising (20)
   - closeness to the 52-week high (15)
   - more volume on up days than down days (10)
   - unusual volume today on an up day (5)

   Points are deducted for overbought (RSI > 70/78), stretched far above the 20-day average,
   very volatile, below the 200-day average, or earnings within about a week. At most 3 names per industry.
3. **AI review:** Claude gets the top 25 with fundamentals, analyst ratings, the last week of headlines,
   earnings dates and a default trade plan. It picks and ranks 10, writes the thesis, catalysts and risks,
   and may adjust the plan. Tickers outside the shortlist are thrown out, and nonsensical price levels
   fall back to the defaults.
4. **Default trade plan:**
   - buy zone: current price down to about 1 ATR (average daily range) or the 20-day average
   - stop: 1.5 ATR below the buy zone, never more than 15% below the price
   - target: 2× the risk

5. **Top Pick (twice a day, 7:30am and 10:30am PT):** Claude Opus reviews the current top 10 with
   deeper data: the last 30 days of prices, 4 quarters of earnings surprises, 90 days of insider buys and
   sells, SEC filings (watching for share-offering filings), sector-ETF strength and full news articles.
   It does a few web searches on 2–3 finalists, then recommends **one stock to buy** with a bull case,
   a bear case, what would prove it wrong, and a plan. It can also say **no buy right now**. "Re-run top pick"
   runs it on demand (capped by `TOP_PICK_MAX_PER_DAY`).

If there's no Anthropic key, or the AI call fails, the page shows the quant top 10 with
number-based reasons instead.

---

## Trading (paper by default)

Orders are only sent when you click. Nothing is ever traded automatically.

- **Trade** (on the Top Pick and every top-10 card) opens a buy form already filled in with the plan's
  buy price, stop and target. You choose the shares, or enter the most you're willing to lose and it
  calculates the shares. **New order** lets you type any symbol.
- **Preview** shows a live IEX quote, the cost, the dollars lost if the stop hits, the dollars gained at
  the target, and warnings. Then press **Place order**.
- **Orders sent:** one bracket order. It's a limit buy, and when that fills, a stop-loss and a
  take-profit are attached; when one fills, the other is canceled. With "Today only", an unfilled buy is
  canceled after the close. The stop and target stay open until filled or canceled (Alpaca cancels open
  orders after 90 days).
- **Your account** lists equity, positions with their stop and target, and buy orders waiting to fill.
  It also has **Edit exits**, **Sell now** and **Cancel** buttons, and a log of recent order activity.
- **Exit manager** (positions with **Auto** checked). Every 15 minutes while the market is open:
  - stop to breakeven at +1R (R = buy price minus the original stop)
  - after +1.5R, trail the stop 2.5× ATR below the highest price since you bought
  - tighten the stop the day before earnings if you're in profit
  - lift the target by 1R when the price is near it and the trend is strong

  Once a day (9:00am PT), Claude reviews each position with news, earnings and trend, and may tighten
  the stop, move the target, or **sell**. Stops are never lowered, and nothing is ever bought. Every
  change is in the activity log with its reason.
- **Compare holdings and the Recommend column:** each holding gets a table that compares it with the
  top 10, the Top Pick and its 3 best same-industry stocks (⚠ means numbers only, not reviewed), all
  with the same columns:
  - screen score
  - upside to target and downside to stop
  - **reward : risk from today's price**
  - 1- and 3-month returns, trend, RSI, volatility and earnings

  The best value in each column is shown in green. Once a day after the 9:00am review (or on request),
  Claude reads exactly this data and sets **Recommend** to **Hold** or **Swap → X** with its reasons.
  "Show exactly what Claude saw" displays the raw input. **Swap into** on any row sells the holding,
  then opens a buy form sized to the proceeds; you place the buy yourself.
- Set `TRADING_PIN` in `.env` to require a PIN for every order action.
- **Live money:** put your live keys in `.env` and set `ALPACA_TRADING_URL=https://api.alpaca.markets`.
  The page then shows a red LIVE MONEY badge. Set a PIN first.

---

## Scorecard, market check and alerts

- **Scorecard**: your account's return compared with the S&P 500 (SPY) over the same period. It also lists
  every closed trade with its exit reason (Stop, Target, AI sold, Swap, You sold), P&L and R multiple, and
  checks the AI's sells and swaps after the fact ("Saved $X" or "Cost $X").
- **Market check**: a banner shows Uptrend, Caution or Downtrend, based on the S&P 500 against its 50- and
  200-day averages. In weak markets the AI raises its bar, and the order form warns you.
- **Alerts** (free ntfy app): install **ntfy** from the App Store or Google Play and subscribe to the channel
  name shown on the page under Your account. You'll get:
  - fills, stop and target hits
  - AI sells and exit changes
  - new swap ideas, the Top Pick, and problems
  - a daily summary after the close

  Set `ALERT_EMAIL` to also get email copies of sells and the daily summary. Digital Ocean blocks normal
  email sending, so ntfy forwards the copies.

---

## Updating (after the GitHub setup)

```
/root/stockscout/update.sh
```

---

## Troubleshooting

- **Browser says the site can't be reached:** check `docker compose ps` (both services should be "running")
  and that you ran the `ufw allow` commands.
- **HTTPS certificate error:** check that `SITE_DOMAIN` matches your IP exactly, then run
  `docker compose logs caddy`.
- **"401" or "forbidden" errors in the app logs:** an Alpaca or Finnhub key is wrong. Fix it in `.env`,
  then run `docker compose up -d`.
- **AI problem banner:** check the Anthropic key, your console credit balance, and your spend limit.
- **Banner saying it's using IEX-only live prices:** Alpaca refused the delayed full-market feed. Prices
  still work but come from a single exchange. Rankings mostly use daily history, so impact is small.

This is a screening and research tool, not financial advice.
