-- Perp desk schema. Applied idempotently at startup (CREATE ... IF NOT EXISTS).
-- Every table that holds trading state carries a `network` column so testnet,
-- mainnet and paper records never mix.

-- ---------- Market data (point in time) ----------
CREATE TABLE IF NOT EXISTS candles (
    symbol      TEXT        NOT NULL,
    interval    TEXT        NOT NULL,
    ts          TIMESTAMPTZ NOT NULL,          -- candle OPEN time
    open        NUMERIC     NOT NULL,
    high        NUMERIC     NOT NULL,
    low         NUMERIC     NOT NULL,
    close       NUMERIC     NOT NULL,
    volume      NUMERIC     NOT NULL,
    closed_at   TIMESTAMPTZ NOT NULL,          -- when the candle became known (open + interval)
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (symbol, interval, ts)
);

CREATE TABLE IF NOT EXISTS funding_rates (
    symbol      TEXT        NOT NULL,
    ts          TIMESTAMPTZ NOT NULL,          -- funding settlement time
    rate        NUMERIC     NOT NULL,          -- hourly rate as a fraction (0.0001 = 0.01%)
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (symbol, ts)
);

CREATE TABLE IF NOT EXISTS market_snapshots (     -- mark price, open interest, current funding
    id            BIGSERIAL PRIMARY KEY,
    symbol        TEXT        NOT NULL,
    ts            TIMESTAMPTZ NOT NULL,
    mark_price    NUMERIC     NOT NULL,
    index_price   NUMERIC,
    open_interest NUMERIC,                     -- in base units
    funding_rate  NUMERIC,                     -- current (predicted) hourly funding
    source        TEXT        NOT NULL,        -- rest | ws
    UNIQUE (symbol, ts, source)
);
CREATE INDEX IF NOT EXISTS market_snapshots_sym_ts ON market_snapshots (symbol, ts DESC);

CREATE TABLE IF NOT EXISTS orderbook_snapshots (
    id      BIGSERIAL PRIMARY KEY,
    symbol  TEXT        NOT NULL,
    ts      TIMESTAMPTZ NOT NULL,
    bids    JSONB       NOT NULL,              -- [[price, size], ...] best first
    asks    JSONB       NOT NULL
);
CREATE INDEX IF NOT EXISTS orderbook_sym_ts ON orderbook_snapshots (symbol, ts DESC);

CREATE TABLE IF NOT EXISTS news_items (
    id           BIGSERIAL PRIMARY KEY,
    source       TEXT        NOT NULL,
    url          TEXT        NOT NULL UNIQUE,
    title        TEXT        NOT NULL,
    summary      TEXT,
    published_at TIMESTAMPTZ NOT NULL,          -- point-in-time key
    ingested_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    symbols      TEXT[]      NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS news_pub ON news_items (published_at DESC);

CREATE TABLE IF NOT EXISTS backfill_cursors (     -- makes the backfill resumable
    job        TEXT NOT NULL,                     -- candles_1h | funding
    symbol     TEXT NOT NULL,
    cursor_ts  TIMESTAMPTZ NOT NULL,              -- everything before this is done
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job, symbol)
);

CREATE TABLE IF NOT EXISTS feed_health (
    feed         TEXT PRIMARY KEY,                -- e.g. ws:BTC, rest:snapshots, news
    last_msg_at  TIMESTAMPTZ,
    last_error   TEXT,
    reconnects   INT NOT NULL DEFAULT 0,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- Agent runs ----------
CREATE TABLE IF NOT EXISTS runs (
    id            UUID PRIMARY KEY,
    symbol        TEXT        NOT NULL,
    as_of         TIMESTAMPTZ NOT NULL,
    network       TEXT        NOT NULL,
    model_profile TEXT        NOT NULL,
    status        TEXT        NOT NULL,          -- running | completed | failed | budget_exceeded
    outcome       TEXT,                          -- trade | no_trade | rejected
    chop_score    NUMERIC,
    chop_detail   JSONB,
    tokens_in     INT NOT NULL DEFAULT 0,
    tokens_out    INT NOT NULL DEFAULT 0,
    cost_usd      NUMERIC NOT NULL DEFAULT 0,
    error         TEXT,
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS runs_started ON runs (started_at DESC);

CREATE TABLE IF NOT EXISTS run_events (           -- the stream the UI replays
    id       BIGSERIAL PRIMARY KEY,
    run_id   UUID        NOT NULL REFERENCES runs(id),
    stage    TEXT        NOT NULL,
    agent    TEXT,
    kind     TEXT        NOT NULL,               -- status | report | debate | intent | verdict | error
    payload  JSONB       NOT NULL,
    ts       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS run_events_run ON run_events (run_id, id);

CREATE TABLE IF NOT EXISTS llm_calls (
    id          BIGSERIAL PRIMARY KEY,
    run_id      UUID,
    role        TEXT NOT NULL,
    model       TEXT NOT NULL,
    tokens_in   INT  NOT NULL,
    tokens_out  INT  NOT NULL,
    cost_usd    NUMERIC NOT NULL,
    latency_ms  INT  NOT NULL,
    attempts    INT  NOT NULL DEFAULT 1,
    ok          BOOLEAN NOT NULL,
    ts          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS decisions (
    id           UUID PRIMARY KEY,
    run_id       UUID        NOT NULL REFERENCES runs(id),
    network      TEXT        NOT NULL,
    symbol       TEXT        NOT NULL,
    action       TEXT        NOT NULL,           -- approve | resize | reject | no_trade
    intent       JSONB,                          -- final OrderIntent (after PM)
    pm_reason    TEXT,
    entry_mark   NUMERIC,
    evidence     JSONB,                          -- row ids every number traces to
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS decision_scores (
    decision_id   UUID PRIMARY KEY REFERENCES decisions(id),
    horizon_hours INT     NOT NULL,
    exit_mark     NUMERIC,
    gross_pnl_usd NUMERIC NOT NULL,
    fees_usd      NUMERIC NOT NULL,
    funding_usd   NUMERIC NOT NULL,
    net_pnl_usd   NUMERIC NOT NULL,
    scored_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- Desk control ----------
CREATE TABLE IF NOT EXISTS desk_state (
    network          TEXT PRIMARY KEY,
    mode             TEXT    NOT NULL DEFAULT 'approval',   -- approval | auto
    trading_unlocked BOOLEAN NOT NULL DEFAULT TRUE,         -- mainnet starts FALSE
    killed           BOOLEAN NOT NULL DEFAULT FALSE,
    killed_at        TIMESTAMPTZ,
    killed_by        TEXT,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS audit_log (           -- append-only (trigger below)
    id        BIGSERIAL PRIMARY KEY,
    ts        TIMESTAMPTZ NOT NULL DEFAULT now(),
    network   TEXT        NOT NULL,
    actor     TEXT        NOT NULL,              -- gate | operator | ui | chat | cli | system
    event     TEXT        NOT NULL,              -- gate_pass | gate_reject | kill | rearm | unlock | approve | ...
    ref_id    TEXT,
    detail    JSONB       NOT NULL
);

CREATE OR REPLACE FUNCTION audit_log_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_log_no_update ON audit_log;
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();

-- ---------- Orders ----------
CREATE TABLE IF NOT EXISTS orders (
    id               UUID PRIMARY KEY,
    client_order_id  BIGINT      NOT NULL,        -- Lighter wants an integer client index
    network          TEXT        NOT NULL,
    decision_id      UUID,
    parent_id        UUID,                        -- stop / take-profit children point to the entry
    symbol           TEXT        NOT NULL,
    side             TEXT        NOT NULL,        -- buy | sell
    order_type       TEXT        NOT NULL,        -- market | limit | stop_market | take_profit_market
    size             NUMERIC     NOT NULL,        -- base units, already rounded to lot size
    price            NUMERIC,                     -- limit or worst price, rounded to tick
    trigger_price    NUMERIC,
    reduce_only      BOOLEAN     NOT NULL DEFAULT FALSE,
    time_in_force    TEXT        NOT NULL DEFAULT 'gtc',
    leverage         NUMERIC,
    state            TEXT        NOT NULL,        -- intent|checked|submitted|acknowledged|partially_filled|filled|cancelled|rejected|expired
    filled_size      NUMERIC     NOT NULL DEFAULT 0,
    avg_fill_price   NUMERIC,
    venue_order_id   TEXT,
    reject_reason    TEXT,
    data_ts          TIMESTAMPTZ,                 -- timestamp of the market-data message the gate used
    acked_at         TIMESTAMPTZ,
    latency_ms       INT,                         -- data_ts -> venue ack
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (network, client_order_id)
);
CREATE INDEX IF NOT EXISTS orders_net_state ON orders (network, state);

CREATE TABLE IF NOT EXISTS order_events (
    id         BIGSERIAL PRIMARY KEY,
    order_id   UUID        NOT NULL REFERENCES orders(id),
    from_state TEXT,
    to_state   TEXT        NOT NULL,
    detail     JSONB,
    ts         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS fills (
    id          BIGSERIAL PRIMARY KEY,
    order_id    UUID        NOT NULL REFERENCES orders(id),
    network     TEXT        NOT NULL,
    symbol      TEXT        NOT NULL,
    side        TEXT        NOT NULL,
    price       NUMERIC     NOT NULL,
    size        NUMERIC     NOT NULL,
    fee_usd     NUMERIC     NOT NULL DEFAULT 0,
    venue_trade_id TEXT,
    ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (network, venue_trade_id)
);

CREATE TABLE IF NOT EXISTS positions (            -- our local book, reconciled against the venue
    network        TEXT    NOT NULL,
    symbol         TEXT    NOT NULL,
    size           NUMERIC NOT NULL DEFAULT 0,    -- signed: + long, - short
    entry_price    NUMERIC,
    realized_pnl   NUMERIC NOT NULL DEFAULT 0,
    funding_paid   NUMERIC NOT NULL DEFAULT 0,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (network, symbol)
);

CREATE TABLE IF NOT EXISTS reconciliations (
    id         BIGSERIAL PRIMARY KEY,
    network    TEXT NOT NULL,
    ts         TIMESTAMPTZ NOT NULL DEFAULT now(),
    ok         BOOLEAN NOT NULL,
    diffs      JSONB NOT NULL
);

-- ---------- Chat ----------
CREATE TABLE IF NOT EXISTS pending_actions (      -- chat write proposals waiting for a UI confirm card
    id          UUID PRIMARY KEY,
    network     TEXT NOT NULL,
    kind        TEXT NOT NULL,                    -- run_analysis | reduce_position | kill
    params      JSONB NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | confirmed | cancelled | executed | failed
    result      JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS eval_results (
    id            BIGSERIAL PRIMARY KEY,
    model_profile TEXT NOT NULL,
    case_id       TEXT NOT NULL,
    passed        BOOLEAN NOT NULL,
    latency_ms    INT,
    cost_usd      NUMERIC,
    detail        JSONB,
    ts            TIMESTAMPTZ NOT NULL DEFAULT now()
);
