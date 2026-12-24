-- Portfolio bot storage (DuckDB). Every price row keeps its source and fetch time.

CREATE TABLE IF NOT EXISTS symbols (
    symbol_id     VARCHAR PRIMARY KEY,   -- 'IN:INFY', 'US:AAPL'
    market        VARCHAR NOT NULL,      -- 'IN' or 'US'
    symbol        VARCHAR NOT NULL,      -- exchange symbol without suffix
    name          VARCHAR,
    isin          VARCHAR,
    exchange      VARCHAR,               -- NSE, BSE, US
    series        VARCHAR,               -- NSE series: EQ, BE, ...
    yf_ticker     VARCHAR,               -- INFY.NS, BRK-B
    fyers_symbol  VARCHAR,               -- NSE:INFY-EQ
    currency      VARCHAR NOT NULL,
    sector        VARCHAR,
    industry      VARCHAR,
    updated_at    TIMESTAMP NOT NULL
);

-- Current positions, replaced per source on every import
CREATE TABLE IF NOT EXISTS positions_current (
    symbol_id   VARCHAR NOT NULL,
    source      VARCHAR NOT NULL,        -- 'zerodha', 'angelone' or 'us_csv'
    quantity    DOUBLE NOT NULL,
    avg_cost    DOUBLE,
    last_price  DOUBLE,
    currency    VARCHAR NOT NULL,
    updated_at  TIMESTAMP NOT NULL,
    PRIMARY KEY (symbol_id, source)
);

-- One copy of positions per day, for history
CREATE TABLE IF NOT EXISTS holdings_snapshot (
    snapshot_date DATE NOT NULL,
    symbol_id     VARCHAR NOT NULL,
    source        VARCHAR NOT NULL,
    quantity      DOUBLE NOT NULL,
    avg_cost      DOUBLE,
    last_price    DOUBLE,
    currency      VARCHAR NOT NULL,
    PRIMARY KEY (snapshot_date, symbol_id, source)
);

CREATE TABLE IF NOT EXISTS prices_daily (
    symbol_id   VARCHAR NOT NULL,
    date        DATE NOT NULL,
    open        DOUBLE,
    high        DOUBLE,
    low         DOUBLE,
    close       DOUBLE,
    adj_close   DOUBLE,
    volume      DOUBLE,
    source      VARCHAR NOT NULL,
    fetched_at  TIMESTAMP NOT NULL,
    PRIMARY KEY (symbol_id, date)
);

CREATE TABLE IF NOT EXISTS corporate_actions (
    symbol_id  VARCHAR NOT NULL,
    date       DATE NOT NULL,
    action     VARCHAR NOT NULL,         -- 'split' or 'dividend'
    value      DOUBLE,
    source     VARCHAR NOT NULL,
    PRIMARY KEY (symbol_id, date, action)
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    provider      VARCHAR PRIMARY KEY,   -- 'zerodha' or 'fyers'
    access_token  VARCHAR NOT NULL,
    user_id       VARCHAR,
    created_at    TIMESTAMPTZ NOT NULL
);

CREATE SEQUENCE IF NOT EXISTS run_seq START 1;

CREATE TABLE IF NOT EXISTS runs (
    run_id       INTEGER PRIMARY KEY DEFAULT nextval('run_seq'),
    kind         VARCHAR NOT NULL,       -- 'refresh_in', 'refresh_us', 'refresh_all'
    started_at   TIMESTAMP NOT NULL,
    finished_at  TIMESTAMP,
    status       VARCHAR NOT NULL,       -- 'running', 'ok', 'partial', 'failed'
    summary      JSON
);

CREATE TABLE IF NOT EXISTS data_quality (
    run_id      INTEGER NOT NULL,
    symbol_id   VARCHAR NOT NULL,
    check_name  VARCHAR NOT NULL,
    status      VARCHAR NOT NULL,        -- 'pass', 'warn', 'fail'
    detail      VARCHAR,
    checked_at  TIMESTAMP NOT NULL,
    PRIMARY KEY (run_id, symbol_id, check_name)
);

-- Engine analyses: one row per stock per analysis. The full engine output is kept in `result`.
CREATE SEQUENCE IF NOT EXISTS analysis_seq START 1;

CREATE TABLE IF NOT EXISTS analyses (
    analysis_id       INTEGER PRIMARY KEY DEFAULT nextval('analysis_seq'),
    symbol_id         VARCHAR NOT NULL,
    run_id            INTEGER,
    engine            VARCHAR NOT NULL,      -- 'india-trade-cli' or 'ai-hedge-fund'
    engine_commit     VARCHAR,
    analyzed_at       TIMESTAMP NOT NULL,
    deep              BOOLEAN NOT NULL,      -- AI debate + synthesis ran
    technical         DOUBLE,                -- common scores, 0-100, 50 = neutral
    fundamental       DOUBLE,
    news              DOUBLE,
    views             JSON,                  -- per horizon: score, view, confidence
    scorecard_verdict VARCHAR,               -- engine's rule-based scorecard verdict
    engine_verdict    VARCHAR,               -- engine's AI verdict (deep only)
    engine_confidence INTEGER,
    insights          JSON,
    result            JSON
);

-- ── Discover: stock list, watchlist, screener (Phase 6) ──────────
-- NSE stock list: every listed equity (for search) and the Nifty 500 flag (screener universe)
CREATE TABLE IF NOT EXISTS universe (
    symbol      VARCHAR PRIMARY KEY,     -- NSE symbol, e.g. 'INFY'
    name        VARCHAR,
    isin        VARCHAR,
    series      VARCHAR,
    industry    VARCHAR,
    nifty500    BOOLEAN NOT NULL,
    updated_at  TIMESTAMP NOT NULL
);

-- Stocks added from the page (config/watchlist.yaml still works too)
CREATE TABLE IF NOT EXISTS watchlist (
    symbol_id  VARCHAR PRIMARY KEY,
    added_at   TIMESTAMP NOT NULL,
    note       VARCHAR
);

-- Screener inputs per stock: technical metrics from a year of prices, and Yahoo fundamentals
CREATE TABLE IF NOT EXISTS screener_snapshot (
    symbol           VARCHAR PRIMARY KEY,
    metrics          JSON,
    prices_at        TIMESTAMP,
    fundamentals     JSON,
    fundamentals_at  TIMESTAMP
);

-- Small key/value store for job bookkeeping (last stock-list refresh, last screener run)
CREATE TABLE IF NOT EXISTS meta_kv (
    key         VARCHAR PRIMARY KEY,
    value       JSON,
    updated_at  TIMESTAMP NOT NULL
);

-- ── IPOs (Phase 7) ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ipos (
    ipo_id        VARCHAR PRIMARY KEY,   -- 'SYMBOL-EQ' (mainboard) or 'SYMBOL-SME'
    symbol        VARCHAR,
    company       VARCHAR NOT NULL,
    board         VARCHAR NOT NULL,      -- 'Mainboard' or 'SME'
    status        VARCHAR NOT NULL,      -- 'upcoming', 'open', 'closed'
    open_date     DATE,
    close_date    DATE,
    price_low     DOUBLE,
    price_high    DOUBLE,
    lot_size      INTEGER,
    issue_size_cr DOUBLE,
    subscription  JSON,                  -- {"total": 2.3, "retail": ..., "nii": ..., "qib": ...}
    details       JSON,                  -- everything else the exchange gave (face value, registrar, documents...)
    first_seen    TIMESTAMP NOT NULL,
    updated_at    TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS ipo_gmp (
    ipo_id      VARCHAR NOT NULL,
    fetched_at  TIMESTAMP NOT NULL,
    gmp         DOUBLE,                  -- ₹ per share; NULL when nothing reliable was found
    gmp_pct     DOUBLE,
    sources     JSON,
    PRIMARY KEY (ipo_id, fetched_at)
);

CREATE SEQUENCE IF NOT EXISTS ipo_analysis_seq START 1;

CREATE TABLE IF NOT EXISTS ipo_analyses (
    analysis_id  INTEGER PRIMARY KEY DEFAULT nextval('ipo_analysis_seq'),
    ipo_id       VARCHAR NOT NULL,
    analyzed_at  TIMESTAMP NOT NULL,
    doc_url      VARCHAR,
    verdict      VARCHAR,
    confidence   INTEGER,
    result       JSON
);

-- ── Funds & FII (Phase 8) ────────────────────────────────────────
-- Quarterly shareholding pattern from NSE filings (percent of shares)
CREATE TABLE IF NOT EXISTS shareholding (
    symbol       VARCHAR NOT NULL,
    quarter_end  DATE NOT NULL,
    promoter     DOUBLE,
    fii          DOUBLE,
    dii          DOUBLE,
    mf           DOUBLE,
    insurance    DOUBLE,
    retail       DOUBLE,
    public       DOUBLE,
    pledged      BOOLEAN,
    fetched_at   TIMESTAMP NOT NULL,
    PRIMARY KEY (symbol, quarter_end)
);

-- Monthly mutual fund portfolio files that were read (downloaded or uploaded)
CREATE TABLE IF NOT EXISTS mf_files (
    file_hash   VARCHAR PRIMARY KEY,   -- sha1 of the file bytes: the same file is never read twice
    amc         VARCHAR,
    month       DATE,                  -- portfolio date (month end)
    source      VARCHAR,               -- URL or 'upload:<name>' or 'inbox:<name>'
    loaded_at   TIMESTAMP NOT NULL,
    schemes     INTEGER,
    holdings    INTEGER,
    status      VARCHAR NOT NULL,      -- 'ok' | 'failed'
    error       VARCHAR
);

-- Equity holdings of each scheme for each month
CREATE TABLE IF NOT EXISTS mf_holdings (
    month      DATE NOT NULL,
    amc        VARCHAR NOT NULL,
    scheme     VARCHAR NOT NULL,
    category   VARCHAR NOT NULL,
    isin       VARCHAR NOT NULL,
    symbol     VARCHAR,                -- NSE symbol when the ISIN is known
    name       VARCHAR,
    quantity   DOUBLE,
    value_cr   DOUBLE,                 -- ₹ crore
    pct_nav    DOUBLE,
    PRIMARY KEY (month, amc, scheme, isin)
);
