-- Execution additions.

-- Operator-controlled settings (active network). Only the CLI and the admin endpoint
-- (operator token) write here; agents and chat have no tool that can.
CREATE TABLE IF NOT EXISTS desk_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Approval flow: an intent waits here until a person approves it in the UI (approval mode).
ALTER TABLE orders ADD COLUMN IF NOT EXISTS approval TEXT NOT NULL DEFAULT 'auto';   -- pending | approved | rejected | auto
ALTER TABLE orders ADD COLUMN IF NOT EXISTS gate_checks JSONB;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS actor TEXT NOT NULL DEFAULT 'system';      -- pipeline | ui | chat | cli

-- The paper venue's own book. Kept separate from our `orders`/`positions` so reconciliation
-- compares two independent records, exactly like a real exchange.
CREATE TABLE IF NOT EXISTS paper_venue_orders (
    client_order_id BIGINT PRIMARY KEY,
    venue_order_id  TEXT   NOT NULL,
    symbol          TEXT   NOT NULL,
    side            TEXT   NOT NULL,
    order_type      TEXT   NOT NULL,
    size            NUMERIC NOT NULL,
    filled          NUMERIC NOT NULL DEFAULT 0,
    price           NUMERIC,
    trigger_price   NUMERIC,
    reduce_only     BOOLEAN NOT NULL,
    status          TEXT   NOT NULL,          -- open | filled | cancelled | rejected
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS paper_venue_positions (
    symbol      TEXT PRIMARY KEY,
    size        NUMERIC NOT NULL DEFAULT 0,
    entry_price NUMERIC
);
CREATE TABLE IF NOT EXISTS paper_venue_fills (
    trade_id        BIGSERIAL PRIMARY KEY,
    client_order_id BIGINT NOT NULL,
    symbol          TEXT NOT NULL,
    side            TEXT NOT NULL,
    price           NUMERIC NOT NULL,
    size            NUMERIC NOT NULL,
    fee             NUMERIC NOT NULL,
    ts              TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE fills ADD COLUMN IF NOT EXISTS realized_pnl NUMERIC NOT NULL DEFAULT 0;
