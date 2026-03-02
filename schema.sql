-- =============================================================================
-- Trading Knowledgebase – TimescaleDB Schema
-- =============================================================================
-- Prerequisites: TimescaleDB extension, pg_partman for range partitioning
-- Run as: psql -U postgres -d trading_kb -f schema.sql

\set ON_ERROR_STOP on
BEGIN;

CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;
CREATE EXTENSION IF NOT EXISTS pg_trgm;       -- trigram index for symbol search
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- ---------------------------------------------------------------------------
-- 1. SYMBOL MASTER
-- ---------------------------------------------------------------------------
CREATE TABLE symbols (
    symbol          TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    asset_class     TEXT NOT NULL,          -- EQUITY | CRYPTO | FX | FUTURES
    exchange        TEXT NOT NULL,
    base_currency   TEXT,
    quote_currency  TEXT,
    lot_size        NUMERIC(20,8),
    tick_size       NUMERIC(20,8),
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    listed_at       TIMESTAMPTZ NOT NULL,
    delisted_at     TIMESTAMPTZ,
    corporate_actions JSONB DEFAULT '[]',   -- splits, dividends, rollovers
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_symbols_asset_class ON symbols(asset_class);
CREATE INDEX idx_symbols_exchange    ON symbols(exchange);
CREATE INDEX idx_symbols_name_trgm   ON symbols USING GIN (name gin_trgm_ops);

-- ---------------------------------------------------------------------------
-- 2. TICK DATA (hypertable – partitioned by time)
-- ---------------------------------------------------------------------------
CREATE TABLE trades (
    id              UUID NOT NULL DEFAULT uuid_generate_v4(),
    exchange_ts     TIMESTAMPTZ(9) NOT NULL,   -- nanosecond precision via epoch
    received_ts     TIMESTAMPTZ(9) NOT NULL DEFAULT NOW(),
    symbol          TEXT NOT NULL REFERENCES symbols(symbol),
    venue           TEXT NOT NULL,
    price           NUMERIC(28, 10) NOT NULL,
    quantity        NUMERIC(28, 10) NOT NULL,
    side            SMALLINT NOT NULL,          -- 1=buy 2=sell
    participant_id  TEXT,
    condition       SMALLINT NOT NULL DEFAULT 0,-- TradeCondition enum
    idempotency_key TEXT,                       -- exactly-once dedup
    CONSTRAINT trades_pk PRIMARY KEY (exchange_ts, id)
) PARTITION BY RANGE (exchange_ts);

SELECT create_hypertable(
    'trades', 'exchange_ts',
    chunk_time_interval => INTERVAL '1 day',
    create_default_indexes => FALSE
);

-- Columnar compression after 7 days
SELECT add_compression_policy('trades', INTERVAL '7 days');
SELECT add_retention_policy('trades', INTERVAL '7 years');  -- regulatory

CREATE UNIQUE INDEX idx_trades_idempotency
    ON trades(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX idx_trades_symbol_ts
    ON trades(symbol, exchange_ts DESC);
CREATE INDEX idx_trades_venue_symbol
    ON trades(venue, symbol, exchange_ts DESC);

-- ---------------------------------------------------------------------------
-- 3. ORDER BOOK SNAPSHOTS
-- ---------------------------------------------------------------------------
CREATE TABLE order_book_snapshots (
    id          BIGSERIAL,
    ts          TIMESTAMPTZ(9) NOT NULL,
    symbol      TEXT NOT NULL REFERENCES symbols(symbol),
    venue       TEXT NOT NULL,
    sequence    BIGINT NOT NULL,
    bids        JSONB NOT NULL,   -- [{price, quantity, orders}, ...]
    asks        JSONB NOT NULL,
    PRIMARY KEY (ts, id)
);

SELECT create_hypertable(
    'order_book_snapshots', 'ts',
    chunk_time_interval => INTERVAL '1 hour'
);
SELECT add_compression_policy('order_book_snapshots', INTERVAL '1 day');

CREATE INDEX idx_obs_symbol_ts ON order_book_snapshots(symbol, ts DESC);

-- ---------------------------------------------------------------------------
-- 4. COMPUTED FEATURE VECTORS
-- ---------------------------------------------------------------------------
CREATE TABLE feature_vectors (
    ts              TIMESTAMPTZ(9) NOT NULL,
    symbol          TEXT NOT NULL REFERENCES symbols(symbol),
    micro_price     DOUBLE PRECISION,
    ofi             DOUBLE PRECISION,  -- order-flow imbalance
    vpin            DOUBLE PRECISION,
    bid_ask_spread  DOUBLE PRECISION,
    mid_price       DOUBLE PRECISION,
    realised_vol    DOUBLE PRECISION,
    depth_imbalance DOUBLE PRECISION,
    custom          JSONB DEFAULT '{}',
    PRIMARY KEY (ts, symbol)
);

SELECT create_hypertable(
    'feature_vectors', 'ts',
    chunk_time_interval => INTERVAL '1 hour'
);
SELECT add_compression_policy('feature_vectors', INTERVAL '6 hours');

-- Continuous aggregate: 1-minute OHLCV
CREATE MATERIALIZED VIEW ohlcv_1m
WITH (timescaledb.continuous) AS
SELECT
    time_bucket('1 minute', exchange_ts) AS bucket,
    symbol,
    venue,
    first(price, exchange_ts)                   AS open,
    MAX(price)                                  AS high,
    MIN(price)                                  AS low,
    last(price, exchange_ts)                    AS close,
    SUM(quantity)                               AS volume,
    COUNT(*)                                    AS trade_count,
    SUM(quantity * price)                       AS notional
FROM trades
GROUP BY bucket, symbol, venue
WITH NO DATA;

SELECT add_continuous_aggregate_policy('ohlcv_1m',
    start_offset => INTERVAL '10 minutes',
    end_offset   => INTERVAL '1 minute',
    schedule_interval => INTERVAL '1 minute'
);

-- ---------------------------------------------------------------------------
-- 5. STRATEGY REGISTRY (immutable, versioned via content-addressed hash)
-- ---------------------------------------------------------------------------
CREATE TABLE strategies (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name            TEXT NOT NULL,
    version         TEXT NOT NULL,            -- semver
    content_hash    TEXT NOT NULL UNIQUE,     -- SHA-256 of canonical JSON
    definition      JSONB NOT NULL,           -- full strategy spec
    author          TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'draft',
    -- ENUM: draft | review | paper_trading | shadow | production | retired
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    promoted_at     TIMESTAMPTZ,
    retired_at      TIMESTAMPTZ,
    uplift_bps      DOUBLE PRECISION,         -- measured live uplift vs baseline
    uplift_pvalue   DOUBLE PRECISION          -- statistical significance
);

CREATE UNIQUE INDEX idx_strategies_name_version ON strategies(name, version);
CREATE INDEX idx_strategies_status ON strategies(status);

-- ---------------------------------------------------------------------------
-- 6. RISK RULE SETS (immutable, git-like)
-- ---------------------------------------------------------------------------
CREATE TABLE risk_rules (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name            TEXT NOT NULL,
    version         TEXT NOT NULL,
    content_hash    TEXT NOT NULL UNIQUE,
    rules           JSONB NOT NULL,
    max_drawdown_pct NUMERIC(6,4) NOT NULL,
    max_position_usd NUMERIC(20,2) NOT NULL,
    correlation_threshold NUMERIC(5,4) NOT NULL,
    position_sizing_algo TEXT NOT NULL,       -- kelly | fixed_frac | vol_target
    approved_by     TEXT,
    approved_at     TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- 7. PERFORMANCE METRICS
-- ---------------------------------------------------------------------------
CREATE TABLE strategy_metrics (
    ts              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    strategy_id     UUID NOT NULL REFERENCES strategies(id),
    symbol          TEXT REFERENCES symbols(symbol),   -- NULL = portfolio-level
    interval        TEXT NOT NULL,            -- 1d | 1w | 1m | ytd | itd
    sharpe          DOUBLE PRECISION,
    sortino         DOUBLE PRECISION,
    calmar          DOUBLE PRECISION,
    alpha           DOUBLE PRECISION,
    beta            DOUBLE PRECISION,
    hit_rate        DOUBLE PRECISION,
    avg_slippage_bps DOUBLE PRECISION,
    pnl_usd         DOUBLE PRECISION,
    num_trades      BIGINT,
    PRIMARY KEY (ts, strategy_id, interval)
);

SELECT create_hypertable('strategy_metrics', 'ts',
    chunk_time_interval => INTERVAL '7 days'
);

-- ---------------------------------------------------------------------------
-- 8. AUDIT LEDGER (append-only)
-- ---------------------------------------------------------------------------
CREATE TABLE audit_ledger (
    id              BIGSERIAL PRIMARY KEY,
    ts              TIMESTAMPTZ(6) NOT NULL DEFAULT NOW(),
    table_name      TEXT NOT NULL,
    operation       TEXT NOT NULL,            -- INSERT | UPDATE | DELETE
    record_id       TEXT NOT NULL,
    actor           TEXT NOT NULL,            -- user_id or bot_id
    diff_hash       TEXT NOT NULL,            -- SHA-256 of before/after diff
    payload         JSONB NOT NULL,
    partition_checksum TEXT                   -- rolling partition hash
);

-- Prevent updates / deletes on audit_ledger via trigger
CREATE OR REPLACE FUNCTION audit_ledger_immutable()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_ledger is immutable';
END; $$;

CREATE TRIGGER trg_audit_ledger_no_update
    BEFORE UPDATE OR DELETE ON audit_ledger
    FOR EACH ROW EXECUTE FUNCTION audit_ledger_immutable();

-- ---------------------------------------------------------------------------
-- 9. MODEL REGISTRY
-- ---------------------------------------------------------------------------
CREATE TABLE ml_models (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name            TEXT NOT NULL,
    version         TEXT NOT NULL,
    strategy_id     UUID REFERENCES strategies(id),
    framework       TEXT NOT NULL,            -- onnx | pytorch | sklearn
    artifact_uri    TEXT NOT NULL,            -- s3:// or gcs:// path
    feature_schema  JSONB NOT NULL,           -- expected feature names + types
    oos_sharpe      DOUBLE PRECISION,         -- out-of-sample Sharpe
    oos_pvalue      DOUBLE PRECISION,
    training_window_start TIMESTAMPTZ,
    training_window_end   TIMESTAMPTZ,
    status          TEXT NOT NULL DEFAULT 'candidate',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (name, version)
);

-- ---------------------------------------------------------------------------
-- 10. BACKTESTING RUNS
-- ---------------------------------------------------------------------------
CREATE TABLE backtest_runs (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    strategy_id     UUID NOT NULL REFERENCES strategies(id),
    start_ts        TIMESTAMPTZ NOT NULL,
    end_ts          TIMESTAMPTZ NOT NULL,
    cutoff_ts       TIMESTAMPTZ NOT NULL,     -- point-in-time correctness marker
    symbols         TEXT[] NOT NULL,
    parameters      JSONB NOT NULL,
    results         JSONB,                    -- populated on completion
    status          TEXT NOT NULL DEFAULT 'queued',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at    TIMESTAMPTZ,
    created_by      TEXT NOT NULL
);

COMMIT;
