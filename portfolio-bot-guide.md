# Portfolio Stock Analysis Bot: the whole conversation, explained

A plain-language record of everything we discussed and built in this thread: what you asked for, what was decided
and why, how the bot works, the problems we hit and how they were fixed, how to run it, and how to set it up again on
another machine.

*Status as of 24 December 2026. Project folder: `C:\Users\vinee\Downloads\claudee`.*

---

## Contents

1. [The goal](#1-the-goal)
2. [Decisions we made](#2-decisions-we-made)
3. [How the conversation went](#3-how-the-conversation-went)
4. [How the bot works](#4-how-the-bot-works)
5. [The page, tab by tab](#5-the-page-tab-by-tab)
6. [Where the data comes from](#6-where-the-data-comes-from)
7. [Brokers: Zerodha, Angel One, Fyers](#7-brokers-zerodha-angel-one-fyers)
8. [Prices and data checks](#8-prices-and-data-checks)
9. [The AI and its limits](#9-the-ai-and-its-limits)
10. [What runs automatically](#10-what-runs-automatically)
11. [Safety and privacy rules](#11-safety-and-privacy-rules)
12. [Problems we hit and how they were fixed](#12-problems-we-hit-and-how-they-were-fixed)
13. [Running it day to day](#13-running-it-day-to-day)
14. [Setting it up on a new machine](#14-setting-it-up-on-a-new-machine)
15. [Settings reference](#15-settings-reference)
16. [Folder map](#16-folder-map)
17. [What's next](#17-whats-next)
18. [Glossary](#18-glossary)

---

## 1. The goal

You wanted a **complete portfolio stock analysis bot**: for every stock you hold, an end-to-end analysis built on
**technical** signals, **fundamentals** and **recent factual news**, with a **view for each investment horizon**
(short, medium, long) and the **key insights** behind it.

Along the way it grew to cover stocks you *don't* hold as well:

| # | Feature you asked for | Where it lives now |
|---|---|---|
| 1 | IPO analyser: read the DRHP and do a full analysis with an AI debate | **IPOs** tab |
| 2 | Search and custom filters for stocks you don't hold, for buying | **Discover** tab |
| 3 | Indian stocks where large / mid / small / flexi-cap funds and FIIs are increasing their stake | **Funds & FII** tab |
| 4 | Stocks that overlap across mutual funds, and funds increasing or cutting stakes | **Funds & FII** tab |
| 5 | A clean, easy-to-read page | The whole page was rebuilt as tabs |
| 6 | Angel One alongside Zerodha | **Settings** tab, plus combined holdings |
| 7 | Download all holdings from both brokers as one CSV, and upload it later to restore them | **Portfolio** tab: **Download CSV** / **Upload CSV** |
| 8 | Common indicators (Nifty 50 / 100 / Bank, VIX, gold, silver, Brent, crude in ₹, USD/INR) without using space | The **market strip**: one thin line under the tabs |

---

## 2. Decisions we made

| Topic | Decision | Why |
|---|---|---|
| **Markets** | India first. US is paused. | You chose to get India running well first. |
| **Budget** | Free sources only. | Your requirement. Nothing paid is used anywhere. |
| **Interface** | A local web page on your PC (`http://127.0.0.1:8000`). | Simplest to build and use. Telegram, scheduled reports and an Android app were dropped. |
| **India engine** | [india-trade-cli](https://github.com/hopit-ai/india-trade-cli), pinned to one version (commit `fd03578`), run as its own separate program. | You picked it. Running it separately keeps it away from your broker keys. |
| **US engine** | [ai-hedge-fund](https://github.com/virattt/ai-hedge-fund). | You picked it for US analysis. Not built yet (paused). |
| **Use of the engines** | Keep every feature of the engines, unless we can do better. | Your instruction. Where we improved on india-trade-cli, it's listed in section 4. |
| **F&O** | Switched off completely. | You won't trade futures and options. |
| **Orders** | The bot cannot place, change or cancel orders. Brokers are used for holdings only. | Safety. |
| **Brokers** | Zerodha Kite Connect *Personal* (free: holdings, but no historical or live prices), then Angel One SmartAPI. Fyers later. | What you have. You plan to open Fyers later. |
| **Indian prices** | Yahoo Finance first. Fyers goes first once you log in to it. Angel One is a backup. | Yahoo needs no login, already handles splits and dividends, and keeps each stock on one source. |
| **AI model** | Google Gemini `gemini-3.5-flash-lite` on the free tier (a local Ollama model also works). | Free. `gemini-2.5-flash` was retired for new users. |
| **Database** | DuckDB: one file, `data/portfolio.duckdb`. | No server to run, and fast for this kind of analysis. |
| **Python** | 3.12. | 3.14 can't be used yet, because the Fyers library pins an older `aiohttp`. |
| **Fund data** | Download fund-house files automatically where possible; upload the rest. | Your choice ("Auto-download AMC files"). |
| **Screener universe** | Nifty 500 plus your watchlist. | Your choice. |
| **IPOs** | List every new and upcoming IPO, with GMP from the web. The AI reads the DRHP **only when you ask**. | Your choice. It keeps AI use, and your free quota, under control. |
| **Build order** | UI + screener → IPOs → Funds & FII → Angel One. | Your choice. |

---

## 3. How the conversation went

### Stage 1: idea and scope
- **You:** described the full bot.
- **Answers to my questions:** both markets; a detailed design spec first; free sources plus your Zerodha Personal API.
- **Done:** a design spec was drafted.

### Stage 2: choosing the engines
- **You:** asked for similar GitHub projects. You chose **ai-hedge-fund** for the US and **india-trade-cli** for India, and said to skip F&O.
- **You:** "web based or android app only", then "only free", then "lets use it as local web page".
- **Decision:** a local web page with free data only.

### Stage 3: building the base (Phase 1)
- **You:** "lets start", "create a folder and use it as working project", and use every repo feature unless we can do better.
- **Built:**
  - holdings loading (Zerodha, plus a US CSV)
  - a symbol master that maps each stock to every data source
  - two years of daily prices per stock in DuckDB
  - data-quality checks, with a "gate" that must pass
  - the web API and page
  - the scheduler
- **Setup bumps:**
  - Python 3.11 wasn't installed. You asked about 3.14, which can't be used because of the Fyers library, and installed 3.12.
  - You asked whether DuckDB was okay. It is: it's a single file and needs no install.
  - The page wouldn't open at first; we worked through setup until the server ran.

### Stage 4: India analysis (Phase 2)
- **You:** "leave US stocks, focus on running IND; I will create and use Fyers after."
- **Built:** the india-trade-cli engine, installed into its own environment (`vendor/.venv-india`), with:
  - six analysts: Technical, Fundamental, News & Macro, Sentiment, Sector Rotation, Risk Manager
  - a scorecard
  - the AI bull/bear debate
  - a fund-manager synthesis and trade plans
- **Fixed along the way:** a setup permission error (read-only files on Windows), a Gemini "400 enum" error, the retired Gemini model (404), and a Windows text-encoding crash (section 12).

### Stage 5: five new features
- **You:** listed the IPO analyser, buy-side search and filters, MF/FII stake increases, fund overlap, and a clean UI.
- **Your answers:** auto-download fund files; screen Nifty 500 plus the watchlist; list all IPOs, with AI only on request and GMP from the web; UI and screener first.
- **Built:** the page rebuilt as tabs, and the **Discover** tab (search, watchlist, screener with presets and custom filters, analyse any stock).

### Stage 6: IPOs
- **You:** "all looks good, lets start with ipo tab".
- **Built:** the IPO list from NSE; a chittorgarh-style detail page; GMP; finding the RHP/DRHP on SEBI; reading the PDF; and a four-step AI analysis.

### Stage 7: fixes
- **"Stuck on refreshing":**
  - **Cause:** every restart repeated Saturday's full AI run, and an interrupted run stayed marked "running".
  - **Fix:** a live progress display, a quick Refresh button, a stricter AI budget, and no repeat debates on the same day.
- **GMP not showing and DRHP failing:**
  - **Fix:** theipolist.in became the first GMP source.
  - **Fix:** a date bug that broke every DRHP analysis was removed.
  - **Fix:** a pasted SEBI page link is now followed through to the PDF.

### Stage 8: Funds & FII
- **You:** "lets start with fund fii".
- **Built:**
  - quarterly promoter / FII / DII / MF stakes from NSE filings
  - monthly fund portfolios: automatic download for PPFAS and Nippon India, plus upload for any other fund house
  - fund buying and selling by category
  - fund overlap

### Stage 9: Angel One
- **You:** "can we add angel one like zerodha".
- **Built:**
  - Angel One holdings: login with a TOTP code, holdings only
  - combined holdings when a stock is held at both brokers
  - a Settings card and a header chip
- **Also fixed:** an older "Invalid Date" bug on the Settings tab.

### Stage 10: Angel One prices, then Yahoo back first
- **You:** "yes add that" (Angel One daily prices).
- **Built:** Angel One as a price source, with automatic fallback when it refuses or rate-limits.
- **Also added:** a check that catches new splits in unadjusted data.
- **You:** "if yahoo was better… revert".
- **Decision:** Yahoo first again, Angel One as backup only. Configurable in `config/settings.yaml` (section 8).

### Stage 11: this guide
- **You:** asked for the whole thread as a Markdown file, then for instructions to set the bot up on another machine (section 14).
- **Also fixed:** Angel One sessions now end at midnight IST, matching Angel's daily logout.

### Stage 12: holdings CSV
- **You:** a CSV of all holdings from Zerodha and Angel One in one file, which the app can read back later.
- **Built:**
  - **Download CSV:** fetches fresh holdings from each logged-in broker and saves one row per broker holding, with prices, P&L, views and scores
  - **Upload CSV:** a preview of what would change for each broker, then **Replace holdings**
- **Also fixed:** the summary showed "₹0 / −100%" for stocks without prices yet.

### Stage 13: market strip
- **You:** common indicators (Nifty 50, 100, Bank, volatility index, gold / silver / Brent / crude in ₹, USD vs INR) on the front page, without using space.
- **Built:** a one-line strip that scrolls and pauses on hover. It was first placed beside the tabs; you preferred it on its own thin line under the tabs, which is tidier. The list can be changed in `config/settings.yaml`.
- **Then:** on your PC it sat still with a scrollbar, because Windows animation effects were off. It now always runs as a live ticker, with a **● Live / Closed** badge, green/red flashes on price changes, and updates every minute while NSE is open.

---

## 4. How the bot works

```
 Your browser  ──(password)──▶  Backend on your PC: http://127.0.0.1:8000  (FastAPI)
                                   │
          ┌────────────────────────┼─────────────────────────────┬──────────────────────┐
          ▼                        ▼                             ▼                      ▼
   Holdings                 Prices + checks                Discover / IPOs /     Scheduler
   Zerodha, Angel One,      Yahoo (main), Fyers,           Funds & FII           (IST times)
   US CSV                   Angel One (backup)             services
          │                        │                             │
          └──────────────▶  DuckDB file: data/portfolio.duckdb  ◀┘
                                   │
                                   ▼
                India engine: a separate program on port 8765
                (india-trade-cli, no broker keys, AI key only)
                                   │
                                   ▼
                     Gemini (free) for the AI debate
```

### What one refresh does
1. **Holdings:** read from Zerodha and Angel One. If a login is missing, it keeps the last known holdings.
2. **Symbol master:** each stock is mapped to its Yahoo, Fyers and Angel One names.
3. **Prices:** two years of daily prices the first time; after that, only the last week.
4. **Data checks:** coverage, gaps, staleness, suspicious jumps and history length.
5. **India analysis:** the six analysts run for every stock. The AI debate runs only within the daily budget (section 9).
6. **Scores and views:** technical, fundamental and news scores (0–100), combined into a view per horizon.

### Views per horizon

| Horizon | Means | Score bands (stocks you hold) | Stocks you don't hold |
|---|---|---|---|
| Short | 2–8 weeks | 70+ **Accumulate**, 50–69 **Hold**, 35–49 **Review**, under 35 **Reduce** | **Buy / Watch / Wait / Avoid** |
| Medium | 6–12 months | same | same |
| Long | 3+ years | same | same |

A horizon shows "Not enough data" when less than half of its weight has data behind it. The weights are in
`backend/scoring/horizon.py`.

### Where we improved on india-trade-cli
- **Fundamental scale:** its Fundamental analyst scored 0–100 while the others scored −100 to +100, so even an empty fundamental result pushed verdicts toward BUY. It's now rescaled.
- **Missing data:** analysts whose data failed to load are left out, instead of voting "weak".
- **Better inputs:** prices come from our checked store; sector rotation knows every holding's sector (theirs covered about 35 large caps); the risk analyst uses your real holdings.
- **F&O removed for certain:** the options analyst never runs, options tools are removed, and any trade plan that names an F&O instrument is dropped.

---

## 5. The page, tab by tab

### Market strip (on every tab)
- **Where:** one thin line under the tabs, on every screen size.
- **What:** Nifty 50, Nifty 100, Bank Nifty, Sensex, Midcap 100, India VIX, USD/INR, gold (₹ per 10 g), silver (₹ per kg), Brent and WTI crude (₹ per barrel), each with its change since the previous close.
- **How it moves:** it runs like a live ticker (about 40 pixels a second), even when Windows animation effects are turned off, and pauses when you point at it. Hover any item for its previous close, source and time.
- **Live badge:** a fixed badge at the left shows a pulsing green **● Live** while NSE is open (weekdays 09:15–15:30 IST; a holiday is spotted because NSE's own clock shows an earlier day), otherwise **Closed**.
- **Price changes:** a value flashes green or red when it moves. Updates happen in place, so the ticker never jumps back to the start.
- **Commodity prices:** international prices converted at the current USD/INR rate. They exclude import duty and GST, so MCX prices in India are higher. Their change is in rupees, including the rupee's own move.
- **Updates:** every minute while NSE is open, every 5 minutes when it's closed; nothing is fetched while the tab is in the background.
- **Changing the list:** edit `market_strip` in `config/settings.yaml`, then restart.

### Portfolio
- All your Indian holdings (Zerodha and Angel One combined), with quantity, average cost, last price, P&L, a view per horizon and the AI view.
- A stock held at both brokers shows once, with quantities added and the average cost weighted. Hover over the quantity to see the split.
- Click a stock to open its full analysis: scores, views, key insights, each analyst's points, the debate and trade plans, and its institutional holding (FII / DII / MF).
- **Run AI analysis now** on that panel runs the full debate for one stock.
- **Download CSV:** fetches fresh holdings from every broker you're logged in to, then saves `holdings-YYYY-MM-DD.csv`.
  - **One row per broker holding:** a stock held at both brokers gives two rows.
  - **Columns:** broker, market, symbol, exchange, ISIN, name, sector, quantity, average cost, invested, last price and its date, current value, P&L, P&L %, the three views, the technical / fundamental / news scores, the AI verdict, and when the holdings were loaded.
  - **Not logged in:** that broker's last known holdings go in the file, and the page says so.
- **Upload CSV:** restores holdings from such a file, or from a hand-made one.
  - **Needed columns:** only `broker`, `symbol` and `quantity`; `avg_cost`, `exchange` and `isin` are used if present. Excel-saved files work too: semicolons, `₹`, thousands separators, and `NSE:INFY` / `INFY-EQ` / `INFY.NS` symbols.
  - **Preview first:** you see what changes for each broker (new stocks, removed stocks, quantity changes). Nothing is saved until you press **Replace holdings**.
  - **Replace per broker:** each broker named in the file has its holdings replaced; brokers not in the file stay as they are. Another broker's name, such as `Groww`, is kept as its own group.
  - **After an upload:** while you're logged in to a broker, the next refresh replaces its rows with live holdings again. Press **Refresh** to load prices for new stocks.

### Discover
- **Find a stock:** any NSE company, by name or symbol. **Analyse** runs the six analysts; **AI debate** runs the full debate.
- **Watchlist:** stocks added with **+ Watch** are refreshed and analysed with your holdings every day.
- **Screener:** Nifty 500 + your watchlist and holdings.
  - **Six presets:** quality at a fair price, momentum, pullback in an uptrend, value, fast growers, debt-free mid & small caps.
  - **Your own filters** on about 35 fields: returns, RSI, moving averages, 52-week range, market cap, size (SEBI's large/mid/small rank rule), P/E, P/B, ROE, debt/equity, growth, margins, dividend yield.

### Funds & FII
- **FII & MF stakes (quarterly):**
  - promoter, FII, DII and MF holdings from NSE shareholding filings, with the change from last quarter
  - filters: FII buying, MF buying, both, DII buying, FII selling, promoter selling
- **Fund buying (monthly):** by category (large, mid, small, flexi-cap and others):
  - new entries, additions, cuts and exits
  - how many funds hold each stock
  - approximate net buying in ₹ crore
  - each fund is compared with its own previous month, and splits and bonuses are recognised
- **Funds & overlap:** every loaded fund with its changes, and a two-fund overlap.
- **Fund portfolio files:**
  - PPFAS and Nippon India download automatically.
  - Most other fund houses build their download pages with JavaScript, so download their monthly Excel file in your browser and upload it on the tab, or drop it into `data/mf-portfolios/inbox/`.
  - Any fund house's file can be read.

### IPOs
- **The list:** open, upcoming and recently closed NSE IPOs (mainboard and SME), with dates, price band, lot size, minimum investment, issue size, subscription by category and GMP.
- **The detail page:** timeline (allotment, refunds and listing on SEBI's T+3 schedule), bid sizes for retail / small HNI / big HNI, GMP with every source, and the offer documents.
- **GMP:**
  - theipolist.in first, then DuckDuckGo / Bing search and the pages found.
  - Implausible values are dropped, and the median across sources is shown.
  - GMP is unofficial and changes daily.
- **AI analysis, only when you press it:**
  - finds the RHP/DRHP on SEBI, or uses a link you paste or a PDF you upload
  - reads the key sections (about 100k characters of a 300–600 page document)
  - runs four AI calls: **facts → bull case → bear case → verdict** (Apply / Apply for listing gains / Neutral / Avoid)

### Settings
- Broker cards (Zerodha, Angel One, Fyers), each showing its connection state and the Log in button.
- The Angel One card also shows how Angel prices were used last time.
- India engine and AI status; data checks (the Phase 1 and Phase 2 "gates"); recent refreshes with their notes.
- **Quick refresh** and **Refresh with AI debates** buttons.
- US holdings (paused).

---

## 6. Where the data comes from

| Data | Source | Login needed? | Notes |
|---|---|---|---|
| Your holdings | Zerodha Kite Connect (Personal) | Daily login | Holdings only; the free plan has no price data |
| Your holdings | Angel One SmartAPI | Automatic with a TOTP secret | Holdings only, no orders |
| Indian daily prices | Yahoo Finance (via yfinance) | No | Main source; adjusted for splits; dividends and splits included |
| Indian daily prices | Fyers API | Daily login | Goes first once you set it up |
| Indian daily prices | Angel One candles | Same Angel login | Backup when Yahoo can't supply a stock |
| Stock list and search | NSE equity list, Nifty 500 list | No | Refreshed weekly; Yahoo search as fallback |
| Screener figures | Yahoo prices and fundamentals | No | Prices on weekday evenings, fundamentals on Sundays |
| FII / DII / MF stakes | NSE shareholding filings (XBRL) | No | Quarterly; updated weekly |
| Fund portfolios | Fund-house monthly files | No | PPFAS and Nippon automatic; others uploaded |
| Fund categories | AMFI scheme list (NAVAll.txt) | No | Official category for each scheme |
| IPO list and details | NSE IPO pages | No | Weekdays 09:20 and 18:20 IST |
| Offer documents | SEBI filings (RHP / DRHP PDFs) | No | Found automatically, or link / upload |
| GMP | theipolist.in, then web search | No | Unofficial |
| News, macro, sentiment | india-trade-cli's own free sources | No | Used by the engine's analysts |
| Market strip: NSE indices, India VIX | NSE allIndices feed (Yahoo as fallback) | No | One call for all indices; every 2 minutes while the page is open |
| Market strip: Sensex, USD/INR, gold, silver, Brent, WTI | Yahoo Finance | No | Commodities converted to ₹ at the live USD/INR rate |
| AI | Google Gemini free tier (or local Ollama) | API key | See section 9 |

---

## 7. Brokers: Zerodha, Angel One, Fyers

### Zerodha (holdings)
1. Create an app on the **Personal** plan at https://developers.kite.trade.
2. Set its redirect URL to exactly `http://127.0.0.1:8000/zerodha/callback`.
3. Put `KITE_API_KEY` and `KITE_API_SECRET` in `.env`.
4. Log in from the Settings tab. The login lapses each morning around **06:00 IST**, so log in again when the page says "login expired".

### Angel One (holdings, plus backup prices)
1. Create a free **Trading APIs** app at https://smartapi.angelbroking.com and copy its API key.
2. Turn on TOTP at https://smartapi.angelbroking.com/enable-totp. Copy the text **under the QR code**: that's your TOTP secret. It is *not* the app's secret key.
3. Put four lines in `.env`: `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN` (your login PIN) and `ANGEL_TOTP_SECRET`.
4. With the TOTP secret, the bot logs in by itself at each refresh. Without it, type the 6-digit code from your authenticator app on the Settings tab once a day.

Things to know:
- **Three calls only:** the code calls just login, holdings and daily candles. Any other Angel One address, including order pages, is refused.
- **One session per key:** Angel allows one active session per API key and client code, so a new login ends the older one. Don't use the same key in another script at the same time.
- **MPIN changes:** changing your MPIN in the Angel app ends every API session. The bot logs in again by itself.
- **Midnight logout:** Angel One logs every API session out at midnight. The bot treats Angel logins as ending at midnight IST, and logs in again by itself when the TOTP secret is set.
- **Not tested live yet:** I couldn't reach Angel One from here, so your first real login is the first real test. The page shows Angel's own error message if anything fails.

### Fyers (later)
When you open a Fyers account, create an app at https://myapi.fyers.in with the redirect URL
`http://127.0.0.1:8000/fyers/callback`, fill in `FYERS_APP_ID` and `FYERS_SECRET_KEY`, and log in from Settings
each day. Fyers then becomes the first price source for Indian stocks.

---

## 8. Prices and data checks

### Order of sources for Indian stocks
1. **Fyers**, if you logged in today.
2. **Yahoo Finance**: the main source.
3. **Angel One**, as a backup, only for a stock Yahoo can't supply that day.

To change Angel's role, set `angel_prices` in `config/settings.yaml`:
- `fallback` (default): Yahoo first, Angel only as a backup
- `first`: Angel before Yahoo
- `off`: never use Angel for prices

**Why Yahoo comes before Angel One:**
- **No login:** a Yahoo refresh never depends on a daily sign-in or on Angel accepting your key.
- **Splits and dividends included:** Yahoo already adjusts for them.
- **One source per stock:** each stock stays on one source from day to day. Switching sources reloads the whole history.
- **Angel's real weaknesses:** its price service often refuses newer API keys ("AG8004 Invalid API Key") even when login works, and it often wrongly says "too many requests".
- **Angel's advantage:** its figures come straight from the exchange. Yahoo occasionally has a bad or late day; the data checks flag those.

### Rules the price loader follows
- **One source per stock:** a stock's whole series always comes from one source. Changing source reloads all of it.
- **Incremental updates:** daily refreshes fetch only the last week.
- **Retroactive changes:** a new split, or a new dividend from Yahoo, triggers a full reload, because past prices change.
- **Fyers and Angel One prices aren't split-adjusted:** splits and bonuses are taken from Yahoo and applied, but only when the price drop is visible in the data, so nothing is adjusted twice.
- **Splits Fyers and Angel can't report:** they don't announce splits, so a one-day move of more than **35%** in their data also triggers a full reload. Indian price bands make real moves that size rare.
- **Angel's stock codes:** Angel needs a number for each stock, taken from its public instrument list (about 35 MB). It's downloaded only when Angel is actually needed, at most weekly.
- **Angel switching itself off:** if Angel refuses your key, or says "too many requests" three stocks in a row, it isn't asked again for the rest of that refresh.

### Data checks
These are in `config/settings.yaml` under `quality`:

| Check | Pass / warn / fail |
|---|---|
| Coverage (share of weekdays with a price) | pass at 90%+, fail under 80% |
| Longest gap between two prices | warn over 7 days, fail over 14 days |
| How old the latest price is | warn over 4 days, fail over 7 days |
| One-day jump with no split on record | flagged over 30% |
| History length | may start up to 10 days late and still pass |

Stocks that fail the checks are not analysed until fixed. Warnings still pass, but are worth a look.

---

## 9. The AI and its limits

- **Model:** `gemini-3.5-flash-lite`, free tier: about **10 calls a minute and 500 a day**. A free key comes from https://aistudio.google.com/apikey.
- **Without a key:** the six analysts and the scorecard still run. Only the debate, synthesis and trade plans are skipped.
- **Staying inside the free quota:**
  - **When the debate runs:** for every stock on Saturday's full run; the first time a stock is seen; and on other days only when its rule-based verdict changes.
  - **Budget:** at most **8 AI debates per refresh**. Failed attempts count against the budget, and the AI stops after two failures in a row.
  - **Pacing and retries:** calls are spaced about 7 seconds apart. Busy or quota errors are retried, and quota or retired-model errors are reported clearly.
  - **No repeats:** on a Saturday catch-up, stocks already debated that day are skipped.
  - **Quick refresh:** the header **Refresh** button updates holdings, prices and the six analysts, without AI debates.
- **IPO analysis:** four AI calls per IPO, only when you press the button.

---

## 10. What runs automatically

All times are IST, set in `config/settings.yaml`. Runs missed while the PC was off are caught up when the backend starts.

| Job | When |
|---|---|
| Indian stocks refresh | Mon–Fri 16:45 |
| US stocks refresh (paused) | Tue–Sat 03:15 |
| Full refresh of everything, with AI debates | Saturday 08:30 |
| Screener prices (Nifty 500 + watchlist) | Mon–Fri 17:40 |
| Screener fundamentals | Sunday 09:40 |
| IPO list and GMP | Mon–Fri 09:20 and 18:20 |
| FII / DII / MF stakes from NSE filings | Sunday 11:10 |
| Fund portfolio files (new months only) | 3rd–16th of each month, 19:35 |

---

## 11. Safety and privacy rules

- **No orders:** nothing in the bot can place, modify or cancel an order. Brokers are used for holdings only.
  - Angel One's HTTP layer refuses any address other than login, holdings and daily candles.
  - The India engine runs with no broker login and no order tools; a gate check confirms this.
- **No F&O:** the options analyst, options tools and F&O instruments are all removed.
- **Local only:** the page runs on `127.0.0.1` (your PC only) and needs your `APP_USERNAME` / `APP_PASSWORD`.
- **Secrets stay in `.env`:** the engine process never receives broker or app keys. Variables starting with `KITE_`, `FYERS_`, `APP_`, `ZERODHA` and `ANGEL` are stripped before it starts; it gets only the AI settings.
- **Free only:** no paid service is used.
- **Your files:**
  - Deleting files in your folder is off by default.
  - Your `.env` was never read; only a single line (`AI_MODEL`) was edited when the Gemini model changed.
  - Before any file in your folder was overwritten, it was checked against my last copy, and afterwards verified with checksums.

---

## 12. Problems we hit and how they were fixed

| Problem | Cause | Fix |
|---|---|---|
| `py -3.11` not found | Python 3.11 wasn't installed | Installed Python 3.12 (3.14 is blocked by the Fyers library) |
| India engine setup: PermissionError | Windows marks git's downloaded files read-only, so the setup couldn't replace them | The setup script now clears the read-only flag before removing old files |
| Gemini error 400 (empty enum), giving a fake "HOLD 50%" | Gemini rejects some schema shapes | Schemas are cleaned before sending; a failed debate no longer stores a fake verdict |
| Gemini error 404 | `gemini-2.5-flash` retired for new users | Switched to `gemini-3.5-flash-lite` (one line in `.env`) |
| `UnicodeEncodeError: 'charmap'` | Windows console couldn't print some symbols | The engine writes its output as UTF-8 |
| Refresh stuck on "refreshing" | Restarts repeated Saturday's full AI run; interrupted runs stayed "running" | Interrupted runs marked failed at start; live progress; quick refresh; stricter AI budget; no repeat debates the same day |
| GMP not showing | Big IPO sites stopped publishing GMP after SEBI advisories | theipolist.in became the first source, with web search after it; median across sources |
| DRHP analysis always failed | A date in the request couldn't be converted to JSON | Dates are sent as text |
| Pasted SEBI link failed | It was a web page, not the PDF; and Windows couldn't delete an open temporary file | The page is followed to the PDF, and files are closed before cleanup |
| IPO list sometimes looked empty | The list was read before its status | Status is read first |
| "Invalid Date" next to the Zerodha login | The page added a "Z" to times that already had +05:30 | Fixed; all page times are now shown in IST |
| A stock held at both brokers would show twice | Holdings are stored per broker | They're combined into one row, with the per-broker split shown |
| New splits invisible in Angel / Fyers updates | Those sources don't report corporate actions | A one-day move over 35% triggers a full reload and split adjustment |
| Summary showed "Current value ₹0" and "−100%" | Stocks without prices yet were counted as worth nothing | Value and gain count only priced stocks; the tile says how many are waiting for a price |
| Angel One session counted as valid after midnight | The bot assumed Angel logins last until 06:00 like Zerodha's, but Angel logs everyone out at midnight | Angel sessions now end at midnight IST |

---

## 13. Running it day to day

### Start the bot (Windows)
```bat
cd C:\Users\vinee\Downloads\claudee
.venv\Scripts\activate
python -m backend
```
Then open **http://127.0.0.1:8000** and sign in with your `APP_USERNAME` / `APP_PASSWORD`.

### Daily routine
- **Zerodha:** log in from Settings when it says "login expired" (each morning).
- **Angel One:** logs in by itself if `ANGEL_TOTP_SECRET` is set; otherwise type the code on Settings.
- **Automatic jobs:** the scheduled refreshes run while the backend is running (section 10).
- **Manual refresh:** the header **Refresh** button is a quick update (no AI). **Refresh with AI debates** is on Settings.

### First-time or after an update
- Run `pip install -e ".[dev]"` again when new packages were added.
- Run `python scripts/setup_india_engine.py` once to install the India engine.
- Restart the backend after code changes.

### Useful commands
Run the tests (199 at last count):
```bat
python -m pytest -q
```
Run the data-quality gate (exit code 0 means it passed):
```bat
python -m backend.pipeline.gate
```
Run the India engine's own tests:
```bat
vendor\.venv-india\Scripts\python -m pytest engines/india_vibe/tests
```

### Logs
- `data/logs/backend.log`: the backend
- `data/logs/india-engine.log`: the India engine

---

## 14. Setting it up on a new machine

These steps rebuild the bot from scratch on another computer, or on this one after a reinstall. You need about
30 minutes, an internet connection, and your API keys.

### 14.1 What to copy

The simplest way: copy the whole `claudee` folder to the new machine (USB drive, external disk, or a private cloud
folder), then **delete `.venv` and `vendor\.venv-india` on the new machine** before you start. Those two folders are
Python environments tied to this PC's paths: they won't work elsewhere and get rebuilt in a few minutes.

| Item | Copy it? | Why |
|---|---|---|
| `backend\`, `engines\`, `config\`, `scripts\`, `tests\`, `pyproject.toml`, `README.md`, `.env.example`, this guide | **Yes** | The application itself and its settings |
| `vendor\india-trade-cli-fd03578.zip` | **Yes** | The pinned India engine. With it, setup doesn't need GitHub |
| `.env` | **Yes, privately**, or recreate it (step 5) | It holds your passwords and API keys. Use a USB drive, never email or chat |
| `data\` | **Optional** | Your database: price history, analyses, watchlist, fund files, IPO documents. Without it the bot starts fresh (section 14.8) |
| `.venv\` (about 400 MB), `vendor\.venv-india\` | **No** | Tied to this PC; rebuilt in steps 3 and 4 |
| `vendor\india-trade-cli\`, `__pycache__\`, `*.egg-info\`, `.pytest_cache\` | Not needed | Recreated automatically (copying them does no harm) |

**Tip:** before moving, press **Download CSV** on the Portfolio tab. On the new machine, **Upload CSV** restores your
holdings straight away, even before you log in to the brokers (section 14.8).

**If you copy `data\`:**
- **Stop the backend first** (Ctrl+C in its window), so the database file is complete.
- Copy `portfolio.duckdb` together with `portfolio.duckdb.wal` if that file exists.
- Only one copy of the bot can use a `data\` folder at a time.

**Where to put the folder:** any folder works, for example `C:\Users\<you>\portfolio-bot`. Avoid running it from a
folder that OneDrive, Google Drive or Dropbox is syncing: sync tools can lock or duplicate the live database file.

### 14.2 Step 1: install Python 3.12

Use **Python 3.12**. Newer versions (3.13, 3.14) can't install the Fyers library, which pins an old `aiohttp`.

- **Windows:**
  1. Download the latest **3.12.x** "Windows installer (64-bit)" from https://www.python.org/downloads/windows/.
  2. In the installer, tick **"Add python.exe to PATH"** and keep the **py launcher** option on.
  3. Check it in a new Command Prompt: `py -3.12 --version` should print `Python 3.12.x`.
- **macOS:** the python.org 3.12 installer, or `brew install python@3.12`.
- **Linux:** your package manager's `python3.12` with `python3.12-venv`.

Git is optional. The setup uses the engine zip in `vendor\` first, then git, then a GitHub download.

### 14.3 Step 2: open a terminal in the project folder

**Windows:** open **Command Prompt** (not PowerShell, to avoid one extra step) and go to the folder:
```bat
cd C:\Users\<you>\portfolio-bot
```

### 14.4 Step 3: create the Python environment and install the bot

**Windows (Command Prompt):**
```bat
py -3.12 -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

**macOS / Linux:**
```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

After `activate`, the prompt starts with `(.venv)`. Every later command in these steps assumes it is active. If you
open a new terminal, run the `activate` line again first.

If you use **PowerShell** and activation is blocked ("running scripts is disabled"), run this once and try again:
```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
.venv\Scripts\Activate.ps1
```

### 14.5 Step 4: install the India engine

```bat
python scripts\setup_india_engine.py
```

- **Source:** the engine comes from `vendor\india-trade-cli-fd03578.zip` if you copied it, otherwise from GitHub.
- **Environment:** it gets its own Python environment (`vendor\.venv-india`) and downloads its packages from the internet.
- **Time:** a few minutes.
- **Success:** it ends with **"India engine ready: india-trade-cli @ fd03578"**.
- **Safe to re-run:** if anything fails halfway, run the same command again.

### 14.6 Step 5: create or check `.env`

If you copied your old `.env`, check it's there and skip to step 6. Otherwise create it from the template:
- **Windows:** `copy .env.example .env`, then `notepad .env`
- **macOS / Linux:** `cp .env.example .env`, then open it in any text editor

Fill in:

| Key | Needed? | Where it comes from |
|---|---|---|
| `APP_PASSWORD` | **Required**: the server won't start without it | Make up a long password; it protects the page |
| `GEMINI_API_KEY` | For the AI debate and IPO analysis | https://aistudio.google.com/apikey (free) |
| `KITE_API_KEY`, `KITE_API_SECRET` | For Zerodha holdings | Your existing app at https://developers.kite.trade |
| `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN`, `ANGEL_TOTP_SECRET` | For Angel One holdings | Your existing app at https://smartapi.angelbroking.com |
| `FYERS_APP_ID`, `FYERS_SECRET_KEY` | Later, when you open Fyers | https://myapi.fyers.in |

Your existing API keys work on the new machine as they are. They belong to your broker accounts, not to the
computer, and the Zerodha redirect address (`http://127.0.0.1:8000/zerodha/callback`) is the same on every machine.
Nothing needs changing in the broker developer consoles.

### 14.7 Step 6: start the bot and check it

```bat
python -m backend
```

- Leave this window open: the bot runs (and its scheduled jobs fire) only while it's open.
- Open **http://127.0.0.1:8000** in a browser and sign in with `APP_USERNAME` (default `me`) and your `APP_PASSWORD`.
- On the **Settings** tab, check:
  - **India engine & AI** shows **Ready** and "AI debate: on".
  - **Zerodha** and **Angel One** show "Not set up in .env" only if you left their keys out.

Optional, in a second terminal (activate `.venv` first): run the tests. All of them should pass (199 at last count):
```bat
python -m pytest -q
```

### 14.8 Step 7: connect brokers and load data

1. **Zerodha:** Settings → **Log in**. Your holdings load straight away.
   - **Can't log in yet?** Upload a holdings CSV you downloaded on the old machine (Portfolio → **Upload CSV**). Broker logins later replace those rows with live data.
2. **Angel One:** with `ANGEL_TOTP_SECRET` set, it logs in by itself at the first refresh. Otherwise type the 6-digit code on Settings → **Log in**.
3. **First refresh:** press **Refresh with AI debates** on Settings (or the quick **Refresh** in the header).
   - Without your old `data\` folder, the first run downloads two years of prices for each stock: allow a few seconds per stock.
   - The AI debates are limited to 8 per refresh, so the rest get theirs on later runs.
4. **Discover:** press **Update data** once to fill the screener (prices about 2 minutes; fundamentals update on Sunday).
5. **Funds & FII:** the first stakes download takes 10–20 minutes. Upload any fund-house files you had uploaded before.
6. **Without your old `data\` folder**, also:
   - add your watchlist stocks again with **+ Watch** (stocks in `config\watchlist.yaml` come back automatically)
   - re-upload any fund portfolio files

### 14.9 Broker rules to know when moving machines

- **No static IP needed:** under the 2026 SEBI/NSE rules, Zerodha and Angel One require a registered static IP only for placing, modifying or cancelling orders (and GTTs). Holdings and data calls work from any IP address. This bot never places orders, so moving to another machine or network needs no IP registration.
- **Run it on one machine at a time:** Angel One allows one active session per API key and client code, so a new login ends the previous one. Two machines running the bot would keep logging each other out, and only one copy can use a `data\` folder anyway.
- **Midnight logout:** Angel One logs every API session out at midnight each day. The bot treats Angel sessions as ending at midnight IST, and logs in again by itself at the next refresh when `ANGEL_TOTP_SECRET` is set.

### 14.10 Optional: start the bot automatically when you log in (Windows)

1. Open **Task Scheduler** → **Create Basic Task**. Name it "Portfolio bot"; set the trigger to **When I log on**.
2. **Action:** Start a program.
   - **Program:** `C:\Users\<you>\portfolio-bot\.venv\Scripts\python.exe`
   - **Arguments:** `-m backend`
   - **Start in:** `C:\Users\<you>\portfolio-bot`
3. **Finish:** the bot now starts in the background at each login.
   - To stop it, end the task in Task Scheduler, or end `python.exe` in Task Manager.
   - Runs missed while the PC was off are caught up when it starts.

### 14.11 If something goes wrong

| What you see | What to do |
|---|---|
| `py -3.12` "No suitable Python runtime found" | Python 3.12 isn't installed, or the py launcher was unticked. Re-run the 3.12 installer |
| `pip install` fails on `aiohttp` or `fyers-apiv3` | The environment was made with Python 3.13 or 3.14. Delete `.venv` and redo step 3 with `py -3.12` |
| "Set APP_PASSWORD in .env before starting the server" | Fill in `APP_PASSWORD` in `.env` |
| The page doesn't open | Check the `python -m backend` window is still running and shows no error. If port 8000 is taken (another copy running), close it, or start with `python -m backend --port 8001` (broker redirect URLs then need the new port too) |
| "Could not set lock on file … portfolio.duckdb" | Another copy of the bot is already using the `data\` folder. Close it |
| Settings shows the India engine "Not installed" | Run step 4, then restart the backend |
| India engine setup: PermissionError | Close any program or Explorer window inside the `vendor` folder and run step 4 again |
| AI debate "off" | Add `GEMINI_API_KEY` to `.env` and restart |
| Zerodha login fails | The Kite app's redirect URL must be exactly `http://127.0.0.1:8000/zerodha/callback` |
| Angel One "Invalid totp" (AB1050) | Use the text under the QR code as `ANGEL_TOTP_SECRET`, and make sure the PC clock is set automatically (Windows: Settings → Time & language → Set time automatically) |
| Logs | `data\logs\backend.log` and `data\logs\india-engine.log` |

---

## 15. Settings reference

### `.env` (secrets: never share or commit this file)

| Key | What it is |
|---|---|
| `APP_USERNAME`, `APP_PASSWORD` | Login for the local page |
| `DATA_DIR` | Where the database and caches live (default `./data`) |
| `KITE_API_KEY`, `KITE_API_SECRET` | Zerodha app |
| `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN`, `ANGEL_TOTP_SECRET` | Angel One |
| `FYERS_APP_ID`, `FYERS_SECRET_KEY`, `FYERS_REDIRECT_URL` | Fyers (later) |
| `AI_PROVIDER`, `AI_MODEL`, `GEMINI_API_KEY` | AI (Gemini) |
| `OLLAMA_MODEL` | Optional local AI model instead of Gemini |
| `HISTORY_YEARS` | Years of daily prices to keep (2) |
| `SCHEDULER_ENABLED` | Run the automatic jobs inside the server (true) |

### `config/settings.yaml` (no secrets)

| Section | What it controls |
|---|---|
| `schedule` | All automatic job times (section 10) |
| `prices` | `angel_prices` (fallback / first / off), request sizes, pause between requests, retries |
| `quality` | Data-check thresholds (section 8) |
| `analysis.india` | When AI debates run, and `max_per_run` (8) |
| `market_strip` | The strip's items (label, NSE index name and/or Yahoo symbol, rupee conversion) and `refresh_seconds` (60 while NSE is open; 5 minutes when closed) |

### Other config files
- `config/watchlist.yaml`: extra stocks to analyse (the **+ Watch** button does the same from the page).
- `config/mf_sources.yaml`: fund houses that are downloaded automatically (PPFAS, Nippon India). Add others that publish plain links.

---

## 16. Folder map

```
claudee/
├─ .env                     your secrets (not shared)
├─ .env.example             template for .env
├─ README.md                setup and reference
├─ config/                  settings.yaml, watchlist.yaml, mf_sources.yaml
├─ backend/
│  ├─ __main__.py           starts the server (python -m backend)
│  ├─ api/app.py            all web routes
│  ├─ api/static/index.html the page (tabs)
│  ├─ ingest/               zerodha.py, angelone.py, us_csv.py, symbol_master.py, tokens.py
│  ├─ data/                 prices.py (Yahoo, Fyers), angel_prices.py, quality.py, fyers_auth.py
│  ├─ pipeline/             refresh.py (the refresh steps), gate.py (data-quality gate)
│  ├─ analysis/             india_step.py (sends stocks to the engine, AI budget)
│  ├─ scoring/              horizon views and India scores
│  ├─ discover/             stock list, screener, metrics
│  ├─ ipo/                  NSE list, SEBI documents, GMP, AI analysis service
│  ├─ funds/                NSE shareholding, fund-file parser, fund-house downloads
│  ├─ market/               strip.py (the market strip under the tabs)
│  ├─ storage/              DuckDB schema and queries
│  └─ scheduler.py          automatic jobs
├─ engines/india_vibe/      the India engine service (wraps india-trade-cli) and its client
├─ scripts/                 setup_india_engine.py
├─ tests/                   automated tests
├─ vendor/                  india-trade-cli and its own Python environment
└─ data/                    portfolio.duckdb, logs, caches, mf-portfolios/inbox
```

---

## 17. What's next

- **Fyers:** when you open the account, add its keys, and it becomes the first Indian price source.
- **US analysis (Phase 3):** the ai-hedge-fund engine is planned but paused.
- **More fund houses downloading automatically:** offered earlier, not started. I could use a browser on your PC to find the hidden download links of big fund houses (HDFC, SBI, ICICI and others).
- **Angel One live check:** after your first real login and refresh, look at the Angel One card on Settings: it shows whether holdings loaded and how backup prices were used.

---

## 18. Glossary

| Term | Meaning |
|---|---|
| **DRHP / RHP** | Draft / Red Herring Prospectus: the company's offer document for an IPO, filed with SEBI |
| **GMP** | Grey Market Premium: the unofficial premium traders quote over the IPO price before listing |
| **FII / DII** | Foreign / Domestic Institutional Investors |
| **MF** | Mutual fund |
| **AMC** | Asset Management Company: a fund house, like PPFAS or Nippon India |
| **AMFI** | Association of Mutual Funds in India; publishes the official scheme list and categories |
| **SEBI size rule** | Large cap = top 100 by market cap, mid cap = 101–250, small cap = the rest |
| **XBRL** | The machine-readable format of NSE shareholding filings |
| **F&O** | Futures and options (switched off in this bot) |
| **TOTP** | Time-based one-time password: the 6-digit code from an authenticator app |
| **API key / secret** | Credentials for a broker's app; kept in `.env` |
| **Split / bonus** | Corporate actions that change the share count and price, but not the value; past prices must be adjusted |
| **EQ / BE series** | NSE trading series: EQ is normal; BE is trade-for-trade (delivery only) |
| **T+1 quantity** | Shares bought but not yet settled; counted as held |
| **RSI, P/E, P/B, ROE** | Common technical and valuation measures used in the screener |
| **Gate** | A pass/fail check: Phase 1 = clean prices for every holding; Phase 2 = every Indian holding analysed, with no F&O or orders reachable |
| **DuckDB** | The single-file database the bot uses |
| **FastAPI** | The Python web framework that serves the page and its data |
