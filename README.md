# Portfolio Dashboard + Trading Log

A local, single-user portfolio dashboard and trading journal for multi-asset-class trading
(stocks, ETFs, crypto, forex, options, futures). Everything runs on your machine against a
local SQLite file — no cloud storage.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`:

- `TWELVEDATA_API_KEY` — free key from https://twelvedata.com (used for crypto/forex quotes)
- `TIGER_ID`, `TIGER_ACCOUNT`, `TIGER_PRIVATE_KEY_PATH` — from https://quant.itigerup.com (fallback quotes for stock/etf/option/future)
- `MOOMOO_OPEND_HOST` / `MOOMOO_OPEND_PORT` — leave as defaults if running OpenD locally on the default port. Download OpenD from https://www.moomoo.com/download/OpenAPI, log in, and leave it running (primary quote source for stock/etf/option/future, and required for fundamentals, the screener, and history import — all three go through the same OpenD connection).
- `GEMINI_API_KEY` — free tier, no card needed — from https://aistudio.google.com/apikey (used only when you click "Analyze" on a stock's page; nothing runs automatically). `GEMINI_MODEL` defaults to `gemini-3.6-flash`.
- `SEC_EDGAR_CONTACT_EMAIL` — SEC EDGAR requires a descriptive User-Agent with contact info on every request; no account/key needed otherwise
- `SCREENER_INTERVAL_MINUTES` / `SCREENER_RULE_TIMEOUT_SECONDS` / `SCREENER_MARKET` — background screener cadence, per-rule timeout (whole-market scans are slow server-side), and which market to scan
- `HISTORY_MAX_YEARS_BACK` — how far back to walk when reconstructing trade history from Moomoo fills

Any of these can be left blank — the app still works, it just falls back to manual mark-price
entry for asset classes whose provider isn't configured, and features needing a specific key
(AI filing analysis needs `GEMINI_API_KEY`) show a clear "not configured" message instead of
failing silently.

## Pages

- **Dashboard** — open positions, live P/L, allocation by asset class, sortable columns
- **Trades** — the trading log; log manually, **Sync from Moomoo** (current positions) or
  **Import History** (reconstructed closed trades from filled orders, both via a
  preview-then-apply screen so nothing writes to your log without review)
- **Strategies** — trades tagged with the same "strategy group" (set on a trade's detail page),
  shown together with combined P/L — e.g. a covered call's stock + option legs
- **Calculator** — covered call / cash-secured put payoff calculator, updates live as you type
- **Screener** — scans Moomoo's conditional stock screener (technical, fundamental, and
  momentum rules) on a schedule, plus a manual "Scan now"
- **Stock detail** (linked as `[fin]` next to any symbol) — financial statements (income,
  balance sheet, cash flow, key metrics), shareholders/insiders, dividends, earnings history,
  and an AI filing-analysis section (SEC EDGAR filings summarized for headwinds/tailwinds and
  cross-company implications — needs `GEMINI_API_KEY`)
- **Review** — win rate, avg R, expectancy, max drawdown, equity curve, setup/mistake tag
  breakdowns
- **Journal**, **Backup** — as before

## Run

```bash
uvicorn app.main:app --reload
```

Then open http://127.0.0.1:8000

## Symbol formats

- Stocks/ETFs/options/futures priced via Moomoo/Tiger: use Moomoo-style `MARKET.CODE`, e.g.
  `US.AAPL`, `HK.00700`. A bare symbol like `AAPL` is assumed to be `US.AAPL`.
- Crypto priced via Twelve Data: a bare symbol like `BTC` is expanded to `BTC/USD`.
- Forex priced via Twelve Data: a 6-letter code like `EURUSD` is expanded to `EUR/USD`.

## Backups

Use the **Backup** page to export `trades` and `journal_entries` to timestamped CSVs in
`backups/`, and to re-import a previously exported CSV (matches on row `id`, so it's a safe
round trip, not a general broker-statement importer).

## Notes on live pricing

- Stock/ETF/option/future quotes try Moomoo first, then Tiger, then fall back to the last
  cached price (flagged "stale" in the UI) if both fail.
- Real-time Tiger quotes require an active, separately-purchased market-data subscription on
  your Tiger account — without one you'll likely only get delayed data.
- Prices are cached and only re-fetched after `PRICE_STALENESS_MINUTES` (default 15) to stay
  well under provider rate limits; use the "Refresh prices" button on the dashboard to force
  an immediate refetch.
- Any symbol you can't get live pricing for can be set manually from the dashboard ("Set
  price" under each position).
