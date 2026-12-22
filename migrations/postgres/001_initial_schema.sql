-- PostgreSQL schema migration 001: core tables for Order and Inventory Service.
-- Intended for PostgreSQL 14+ (used by docker-compose.yml via /docker-entrypoint-initdb.d).
-- All money values are stored as BIGINT minor units (paise/cents) to avoid floating-point drift.

CREATE TABLE IF NOT EXISTS schema_migrations (
    filename   TEXT        PRIMARY KEY,
    checksum   TEXT        NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS products (
    id             TEXT        PRIMARY KEY CHECK (length(btrim(id)) > 0),
    name           TEXT        NOT NULL CHECK (length(btrim(name)) > 0),
    currency       CHAR(3)     NOT NULL DEFAULT 'INR',
    price_cents    BIGINT      NOT NULL CHECK (price_cents >= 0),
    available_qty  INTEGER     NOT NULL CHECK (available_qty >= 0),
    reserved_qty   INTEGER     NOT NULL DEFAULT 0 CHECK (reserved_qty >= 0),
    version        INTEGER     NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS orders (
    id                  TEXT        PRIMARY KEY CHECK (length(btrim(id)) > 0),
    customer_id         TEXT,
    status              TEXT        NOT NULL CHECK (status IN ('CONFIRMED', 'CANCELLED', 'FULFILLED')),
    currency            CHAR(3)     NOT NULL,
    total_cents         BIGINT      NOT NULL CHECK (total_cents >= 0),
    idempotency_key     TEXT        NOT NULL UNIQUE CHECK (length(btrim(idempotency_key)) > 0),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    cancelled_at        TIMESTAMPTZ,
    fulfilled_at        TIMESTAMPTZ,
    cancellation_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_orders_status_created_at
    ON orders (status, created_at DESC);

CREATE TABLE IF NOT EXISTS order_items (
    id               BIGSERIAL   PRIMARY KEY,
    order_id         TEXT        NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    product_id       TEXT        NOT NULL REFERENCES products(id),
    product_name     TEXT        NOT NULL,
    unit_price_cents BIGINT      NOT NULL CHECK (unit_price_cents >= 0),
    quantity         INTEGER     NOT NULL CHECK (quantity > 0),
    line_total_cents BIGINT      NOT NULL CHECK (line_total_cents >= 0),
    UNIQUE (order_id, product_id)
);

CREATE INDEX IF NOT EXISTS idx_order_items_order_id
    ON order_items (order_id);

CREATE INDEX IF NOT EXISTS idx_order_items_product_id
    ON order_items (product_id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key           TEXT        PRIMARY KEY CHECK (length(btrim(key)) > 0),
    request_hash  CHAR(64)    NOT NULL,
    order_id      TEXT        NOT NULL UNIQUE REFERENCES orders(id) ON DELETE CASCADE,
    status_code   INTEGER     NOT NULL,
    response_json JSONB       NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS inventory_ledger (
    id              BIGSERIAL   PRIMARY KEY,
    product_id      TEXT        NOT NULL REFERENCES products(id),
    order_id        TEXT        REFERENCES orders(id),
    delta_available INTEGER     NOT NULL,
    delta_reserved  INTEGER     NOT NULL,
    reason          TEXT        NOT NULL CHECK (
                        reason IN (
                            'INITIAL_SEED',
                            'ORDER_RESERVED',
                            'ORDER_CANCELLED',
                            'ORDER_FULFILLED',
                            'MANUAL_RESTOCK'
                        )
                    ),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_inventory_ledger_product_id
    ON inventory_ledger (product_id, id DESC);

CREATE INDEX IF NOT EXISTS idx_inventory_ledger_order_id
    ON inventory_ledger (order_id);
