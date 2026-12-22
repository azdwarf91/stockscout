# Swing Scout

Looks for US stocks with signs of a 50%+ move, three different ways, and shows which way works best.
It is separate from Stock Scout and contains no code that can place an order.

| Version | Its reason to expect a move |
|---|---|
| Numbers | An 8%+ up day on heavy volume in the past 60 trading days |
| News | A company announcement (SEC 8-K) of raised guidance, a contract, an approval, or good trial results, or a new 5% investor, with no red flags |
| Insiders | Executives or directors buying their own stock in the past 6 months |

All three also need sales growth of 15%+ that is speeding up, a new 52-week high on strong volume,
a 6-month return at least 10 points ahead of the S&P 500, and no heavy share sales or cash shortage.
Companies are roughly $300 million to $10 billion in size.

## Install or update

In the droplet's web console, from this folder:

    sudo bash install.sh

It asks for Alpaca **paper** keys, an email address (the SEC requires one), and a password for the site.
These stay on the droplet in `/var/lib/swingscout`. Never put them in this repository.

## Normal web address

    sudo bash connect.sh         (undo with: sudo bash connect.sh undo)

Serves the site through the web server Stock Scout already runs, with a trusted certificate, and stops
exposing the extra port. It adds `docker-compose.override.yml` beside Stock Scout and edits none of its files.

## Data, all free

Alpaca (prices, news), SEC EDGAR (financials, filings, insider trades), FINRA (short interest).

## Known limits

- Some delisted companies cannot be matched to their filings, so the backtest may look better than reality.
- Announcements are sorted by keywords, and some will be misread.
- Alpaca's free news has no history, so its headlines are shown but never create a match.
- Testing three versions raises the odds that one looks good by luck. Trust the track record more over time.
- The pass mark was set before any results. Do not loosen the rules to get a pass.

Leads to research, not financial advice.

## Remove

Run `sudo bash connect.sh undo` first if you used it.

    sudo systemctl disable --now swingscout swingscout-nightly.timer
    sudo rm -rf /opt/swingscout /var/lib/swingscout /etc/systemd/system/swingscout*

## Check the results

Read-only. Prints results and headlines, never keys.

    sudo runuser -u swingscout -- env SWING_HOME=/var/lib/swingscout python3 - < check.py
