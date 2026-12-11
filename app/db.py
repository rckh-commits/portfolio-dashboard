import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "dashboard.db"

TABLES = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_class TEXT NOT NULL CHECK (asset_class IN ('stock','etf','crypto','forex','option','future')),
    broker TEXT NOT NULL DEFAULT 'moomoo',
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('long','short')),
    quantity REAL NOT NULL,
    entry_date TEXT NOT NULL,
    entry_price REAL NOT NULL,
    stop_price REAL,
    target_price REAL,
    exit_date TEXT,
    exit_price REAL,
    fees REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
    setup_tag TEXT,
    mistake_tag TEXT,
    strategy_group TEXT,
    notes TEXT,
    r_multiple REAL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS price_cache (
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    price REAL NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('moomoo','tiger','twelvedata','manual')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (symbol, asset_class)
);

CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER REFERENCES trades(id) ON DELETE CASCADE,
    entry_date TEXT NOT NULL DEFAULT (datetime('now')),
    prompt_key TEXT,
    response_text TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS journal_insights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    generated_at TEXT NOT NULL DEFAULT (datetime('now')),
    content TEXT NOT NULL,
    entry_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS screener_hits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scanned_at TEXT NOT NULL DEFAULT (datetime('now')),
    symbol TEXT NOT NULL,
    rule_name TEXT NOT NULL,
    rule_category TEXT NOT NULL CHECK (rule_category IN ('technical','fundamental','momentum')),
    details TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (symbol, rule_name, scanned_at)
);

CREATE TABLE IF NOT EXISTS ai_analysis (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    generated_at TEXT NOT NULL DEFAULT (datetime('now')),
    content TEXT NOT NULL,
    source_filings TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS earnings_call_analysis (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    generated_at TEXT NOT NULL DEFAULT (datetime('now')),
    content TEXT NOT NULL,
    sources TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS trade_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    strategy_group TEXT NOT NULL,
    quantity REAL NOT NULL CHECK (quantity > 0),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS gex_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    captured_at TEXT NOT NULL DEFAULT (datetime('now')),
    source_timestamp TEXT,
    spot_price REAL NOT NULL,
    net_gex REAL NOT NULL,
    flip_level REAL,
    regime TEXT NOT NULL CHECK (regime IN ('positive','negative')),
    verdict TEXT NOT NULL CHECK (verdict IN ('green','yellow','red')),
    atm_strike REAL,
    short_dte INTEGER,
    long_dte INTEGER,
    short_iv REAL,
    long_iv REAL,
    iv_differential REAL,
    key_strikes_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The reference price "today's P/L" is measured against for each open
-- position. There's no historical price feed to pull an official prior
-- close from, so this takes the pragmatic approximation of "the first
-- price observed today" -- set once per calendar day (see daily_pnl.py)
-- and left alone until the next day rolls over, so it holds steady as a
-- stable same-day baseline rather than drifting with every refresh.
CREATE TABLE IF NOT EXISTS daily_baseline (
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    price REAL NOT NULL,
    baseline_date TEXT NOT NULL,
    PRIMARY KEY (symbol, asset_class)
);

-- Single landing spot for every alert this app raises: GEX session checks,
-- news, insider/congressional trading, and X-account signals. severity
-- doubles as the materiality flag -- 'info' is logged only, 'watch'/'urgent'
-- get pushed to Telegram (see notify.py). UNIQUE(category, symbol, title)
-- is the dedup mechanism, same spirit as screener_hits' unique constraint:
-- each scanner builds a title that's naturally unique per real-world event
-- (an SEC accession number, an article URL, a crossing date) and inserts
-- with INSERT OR IGNORE.
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    category TEXT NOT NULL CHECK (category IN ('gex','news','insider','politician','x_signal','trade_sync','screener','expiry','digest','swing')),
    symbol TEXT,
    title TEXT NOT NULL,
    body TEXT,
    severity TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info','watch','urgent')),
    source_url TEXT,
    sent_at TEXT,
    UNIQUE (category, symbol, title)
);

-- Sector/industry cache for the news scanner, sourced from Alpha Vantage's
-- OVERVIEW endpoint. Sector rarely changes, so this is a long-lived cache
-- rather than a per-scan lookup -- the free tier's 25 requests/day cap
-- means backfilling it has to be throttled across multiple days for a
-- portfolio with more than a couple of new symbols.
CREATE TABLE IF NOT EXISTS symbol_sector (
    symbol TEXT PRIMARY KEY,
    sector TEXT,
    industry TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Every material insider (SEC Form 4) transaction ingested by the
-- whole-market daily scan, not just ones touching held tickers -- kept
-- around (not just as one-off alerts) so trend/cluster detection can query
-- "how many distinct insiders bought this ticker in the last N days"
-- across multiple days' scans, not just a single run's snapshot.
CREATE TABLE IF NOT EXISTS insider_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    accession TEXT NOT NULL,
    cik TEXT,
    ticker TEXT,
    company_name TEXT,
    owner_name TEXT,
    is_officer INTEGER NOT NULL DEFAULT 0,
    is_director INTEGER NOT NULL DEFAULT 0,
    officer_title TEXT,
    transaction_code TEXT,
    shares REAL,
    price REAL,
    value REAL,
    transaction_date TEXT,
    filed_date TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (accession, owner_name, transaction_date, shares, transaction_code)
);

-- Congressional trading (STOCK Act Periodic Transaction Reports), via
-- Financial Modeling Prep's senate-latest/house-latest feeds -- same
-- cluster-detection purpose as insider_transactions. Amounts are disclosed
-- as ranges (not exact dollars, unlike Form 4), so amount_low/high/mid are
-- all kept -- mid is what materiality/clustering is judged on.
CREATE TABLE IF NOT EXISTS congress_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chamber TEXT NOT NULL CHECK (chamber IN ('senate','house')),
    member_name TEXT,
    state_or_district TEXT,
    owner TEXT,
    ticker TEXT,
    asset_description TEXT,
    type TEXT,
    amount_low REAL,
    amount_high REAL,
    amount_mid REAL,
    transaction_date TEXT,
    disclosure_date TEXT NOT NULL,
    source_url TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source_url, ticker, type, amount_low, transaction_date)
);

-- Cached raw Tiger fill history for the wheel tracker (app/tiger_sync.py,
-- app/wheel_tracker.py). A full fetch_filled_orders() call pages back
-- WHEEL_LOOKBACK_DAYS (10y) in <=90-day windows against Tiger's live API --
-- real-world rate limit hit: two page reloads a few seconds apart tripped
-- Tiger's 120-calls/min cap on filled_orders and errored the page. Fills
-- are now synced into this table only on an explicit "Sync from Tiger"
-- (POST /wheel/{symbol}/sync), and every page view/min-strike calculation
-- reads from here instead of re-fetching live. order_id is Tiger's own
-- fill identifier -- the natural dedup key, same role as screener_hits'
-- unique constraint elsewhere in this app.
-- Unadjusted daily closes for a wheel-tracked underlying, refreshed on
-- "Sync from Tiger" (tiger_sync.store_closes). wheel_tracker uses them to
-- tell a worthless expiry from an assignment when Tiger closes a contract
-- with a $0 fill either way.
CREATE TABLE IF NOT EXISTS underlying_closes (
    symbol TEXT NOT NULL,
    day TEXT NOT NULL,
    close REAL NOT NULL,
    PRIMARY KEY (symbol, day)
);

CREATE TABLE IF NOT EXISTS tiger_fills (
    order_id TEXT PRIMARY KEY,
    underlying TEXT NOT NULL,
    symbol TEXT NOT NULL,
    asset_class TEXT NOT NULL,
    action TEXT NOT NULL,
    quantity REAL NOT NULL,
    price REAL NOT NULL,
    commission REAL NOT NULL DEFAULT 0,
    trade_time INTEGER,
    put_call TEXT,
    strike REAL,
    expiry TEXT,
    synced_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Run only after MIGRATIONS, since some indexes reference columns that only
# exist on a pre-existing database once the migration has added them.
INDEXES = """
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades(symbol);
CREATE INDEX IF NOT EXISTS idx_trades_strategy_group ON trades(strategy_group);
CREATE INDEX IF NOT EXISTS idx_journal_trade ON journal_entries(trade_id);
CREATE INDEX IF NOT EXISTS idx_screener_hits_symbol ON screener_hits(symbol);
CREATE INDEX IF NOT EXISTS idx_ai_analysis_symbol ON ai_analysis(symbol);
CREATE INDEX IF NOT EXISTS idx_earnings_call_analysis_symbol ON earnings_call_analysis(symbol);
CREATE INDEX IF NOT EXISTS idx_gex_snapshots_ticker_captured ON gex_snapshots(ticker, captured_at);
CREATE INDEX IF NOT EXISTS idx_trade_allocations_trade ON trade_allocations(trade_id);
CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at);
CREATE INDEX IF NOT EXISTS idx_alerts_category ON alerts(category);
CREATE INDEX IF NOT EXISTS idx_alerts_symbol ON alerts(symbol);
CREATE INDEX IF NOT EXISTS idx_insider_transactions_ticker ON insider_transactions(ticker);
CREATE INDEX IF NOT EXISTS idx_insider_transactions_filed_date ON insider_transactions(filed_date);
CREATE INDEX IF NOT EXISTS idx_congress_transactions_ticker ON congress_transactions(ticker);
CREATE INDEX IF NOT EXISTS idx_congress_transactions_disclosure_date ON congress_transactions(disclosure_date);
CREATE INDEX IF NOT EXISTS idx_tiger_fills_underlying ON tiger_fills(underlying);
"""

# Columns added after the initial release -- CREATE TABLE IF NOT EXISTS above
# doesn't retrofit them onto a database that already exists.
MIGRATIONS = [
    ("trades", "strategy_group", "ALTER TABLE trades ADD COLUMN strategy_group TEXT"),
    # Tags each trade by which broker it was synced from (or 'manual' for a
    # hand-entered row) -- needed once a second broker (Tiger) started
    # auto-syncing into this same table, so each broker's reconciliation
    # ("not in my live position list anymore = closed") only ever touches
    # its own rows, never the other broker's.
    ("trades", "broker", "ALTER TABLE trades ADD COLUMN broker TEXT NOT NULL DEFAULT 'moomoo'"),
]


def get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _run_migrations(conn: sqlite3.Connection) -> None:
    for table, column, statement in MIGRATIONS:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(statement)
    conn.commit()


def _migrate_alerts_category_constraint(conn: sqlite3.Connection) -> None:
    """SQLite can't ALTER a CHECK constraint in place -- recreate the table
    with 'trade_sync' added to the category list (for the automated
    position-sync job) and copy every existing row across, preserving ids.
    The guard checks the live table's own CREATE statement rather than a
    separate version flag, so this is naturally a no-op on every run after
    the first, and a no-op entirely on a fresh install (TABLES above
    already has the new constraint, so CREATE TABLE IF NOT EXISTS wins)."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='alerts'").fetchone()
    if row is None or "trade_sync" in row["sql"]:
        return

    conn.executescript("""
        CREATE TABLE alerts_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            category TEXT NOT NULL CHECK (category IN ('gex','news','insider','politician','x_signal','trade_sync')),
            symbol TEXT,
            title TEXT NOT NULL,
            body TEXT,
            severity TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info','watch','urgent')),
            source_url TEXT,
            sent_at TEXT,
            UNIQUE (category, symbol, title)
        );
        INSERT INTO alerts_new (id, created_at, category, symbol, title, body, severity, source_url, sent_at)
            SELECT id, created_at, category, symbol, title, body, severity, source_url, sent_at FROM alerts;
        DROP TABLE alerts;
        ALTER TABLE alerts_new RENAME TO alerts;
    """)
    conn.commit()


def _migrate_alerts_category_constraint_v2(conn: sqlite3.Connection) -> None:
    """Same rebuild as _migrate_alerts_category_constraint above, adding
    'screener' (for the short-squeeze-scan Telegram summary). Same
    no-op-after-first-run guard."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='alerts'").fetchone()
    if row is None or "screener" in row["sql"]:
        return

    conn.executescript("""
        CREATE TABLE alerts_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            category TEXT NOT NULL CHECK (category IN ('gex','news','insider','politician','x_signal','trade_sync','screener')),
            symbol TEXT,
            title TEXT NOT NULL,
            body TEXT,
            severity TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info','watch','urgent')),
            source_url TEXT,
            sent_at TEXT,
            UNIQUE (category, symbol, title)
        );
        INSERT INTO alerts_new (id, created_at, category, symbol, title, body, severity, source_url, sent_at)
            SELECT id, created_at, category, symbol, title, body, severity, source_url, sent_at FROM alerts;
        DROP TABLE alerts;
        ALTER TABLE alerts_new RENAME TO alerts;
    """)
    conn.commit()


def _migrate_alerts_category_constraint_v3(conn: sqlite3.Connection) -> None:
    """Same rebuild as _migrate_alerts_category_constraint above, adding
    'expiry' (for the weekly options-expiry digest). Same no-op-after-
    first-run guard."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='alerts'").fetchone()
    if row is None or "expiry" in row["sql"]:
        return

    conn.executescript("""
        CREATE TABLE alerts_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            category TEXT NOT NULL CHECK (category IN ('gex','news','insider','politician','x_signal','trade_sync','screener','expiry')),
            symbol TEXT,
            title TEXT NOT NULL,
            body TEXT,
            severity TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info','watch','urgent')),
            source_url TEXT,
            sent_at TEXT,
            UNIQUE (category, symbol, title)
        );
        INSERT INTO alerts_new (id, created_at, category, symbol, title, body, severity, source_url, sent_at)
            SELECT id, created_at, category, symbol, title, body, severity, source_url, sent_at FROM alerts;
        DROP TABLE alerts;
        ALTER TABLE alerts_new RENAME TO alerts;
    """)
    conn.commit()


def _migrate_alerts_category_constraint_v4(conn: sqlite3.Connection) -> None:
    """Same rebuild as _migrate_alerts_category_constraint above, adding
    'digest' (for the morning checklist digest). Same no-op-after-first-run
    guard."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='alerts'").fetchone()
    if row is None or "digest" in row["sql"]:
        return

    conn.executescript("""
        CREATE TABLE alerts_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            category TEXT NOT NULL CHECK (category IN ('gex','news','insider','politician','x_signal','trade_sync','screener','expiry','digest')),
            symbol TEXT,
            title TEXT NOT NULL,
            body TEXT,
            severity TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info','watch','urgent')),
            source_url TEXT,
            sent_at TEXT,
            UNIQUE (category, symbol, title)
        );
        INSERT INTO alerts_new (id, created_at, category, symbol, title, body, severity, source_url, sent_at)
            SELECT id, created_at, category, symbol, title, body, severity, source_url, sent_at FROM alerts;
        DROP TABLE alerts;
        ALTER TABLE alerts_new RENAME TO alerts;
    """)
    conn.commit()


def _migrate_alerts_category_constraint_v5(conn: sqlite3.Connection) -> None:
    """Same rebuild as _migrate_alerts_category_constraint above, adding
    'swing' (for the hourly swing-setup scanner). Same no-op-after-first-run
    guard."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='alerts'").fetchone()
    if row is None or "swing" in row["sql"]:
        return

    conn.executescript("""
        CREATE TABLE alerts_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            category TEXT NOT NULL CHECK (category IN ('gex','news','insider','politician','x_signal','trade_sync','screener','expiry','digest','swing')),
            symbol TEXT,
            title TEXT NOT NULL,
            body TEXT,
            severity TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info','watch','urgent')),
            source_url TEXT,
            sent_at TEXT,
            UNIQUE (category, symbol, title)
        );
        INSERT INTO alerts_new (id, created_at, category, symbol, title, body, severity, source_url, sent_at)
            SELECT id, created_at, category, symbol, title, body, severity, source_url, sent_at FROM alerts;
        DROP TABLE alerts;
        ALTER TABLE alerts_new RENAME TO alerts;
    """)
    conn.commit()


def init_db() -> None:
    conn = get_connection()
    try:
        conn.executescript(TABLES)
        conn.commit()
        _run_migrations(conn)
        _migrate_alerts_category_constraint(conn)
        _migrate_alerts_category_constraint_v2(conn)
        _migrate_alerts_category_constraint_v3(conn)
        _migrate_alerts_category_constraint_v4(conn)
        _migrate_alerts_category_constraint_v5(conn)
        conn.executescript(INDEXES)
        conn.commit()
    finally:
        conn.close()
