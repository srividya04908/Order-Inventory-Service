-- SQLite schema migration 001: core tables for Order and Inventory Service.
-- All money values are stored as integer minor units (e.g. paise/cents) to avoid
-- floating-point rounding errors.

CREATE TABLE IF NOT EXISTS products (
    id             TEXT    PRIMARY KEY CHECK (length(trim(id)) > 0),
    name           TEXT    NOT NULL CHECK (length(trim(name)) > 0),
    currency       TEXT    NOT NULL DEFAULT 'INR' CHECK (length(currency) = 3),
    price_cents    INTEGER NOT NULL CHECK (price_cents >= 0),
    available_qty  INTEGER NOT NULL CHECK (available_qty >= 0),
    reserved_qty   INTEGER NOT NULL DEFAULT 0 CHECK (reserved_qty >= 0),
    version        INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at     TEXT    NOT NULL,
    updated_at     TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id                  TEXT    PRIMARY KEY CHECK (length(trim(id)) > 0),
    customer_id         TEXT,
    status              TEXT    NOT NULL CHECK (status IN ('CONFIRMED', 'CANCELLED', 'FULFILLED')),
    currency            TEXT    NOT NULL CHECK (length(currency) = 3),
    total_cents         INTEGER NOT NULL CHECK (total_cents >= 0),
    idempotency_key     TEXT    NOT NULL UNIQUE CHECK (length(trim(idempotency_key)) > 0),
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL,
    cancelled_at        TEXT,
    fulfilled_at        TEXT,
    cancellation_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_orders_status_created_at
    ON orders (status, created_at DESC);

CREATE TABLE IF NOT EXISTS order_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         TEXT    NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    product_id       TEXT    NOT NULL REFERENCES products(id),
    product_name     TEXT    NOT NULL,
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents >= 0),
    quantity         INTEGER NOT NULL CHECK (quantity > 0),
    line_total_cents INTEGER NOT NULL CHECK (line_total_cents >= 0),
    UNIQUE (order_id, product_id)
);

CREATE INDEX IF NOT EXISTS idx_order_items_order_id
    ON order_items (order_id);

CREATE INDEX IF NOT EXISTS idx_order_items_product_id
    ON order_items (product_id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key           TEXT    PRIMARY KEY CHECK (length(trim(key)) > 0),
    request_hash  TEXT    NOT NULL CHECK (length(request_hash) = 64),
    order_id      TEXT    NOT NULL UNIQUE REFERENCES orders(id) ON DELETE CASCADE,
    status_code   INTEGER NOT NULL,
    response_json TEXT    NOT NULL,
    created_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS inventory_ledger (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id      TEXT    NOT NULL REFERENCES products(id),
    order_id        TEXT    REFERENCES orders(id),
    delta_available INTEGER NOT NULL,
    delta_reserved  INTEGER NOT NULL,
    reason          TEXT    NOT NULL CHECK (
                        reason IN (
                            'INITIAL_SEED',
                            'ORDER_RESERVED',
                            'ORDER_CANCELLED',
                            'ORDER_FULFILLED',
                            'MANUAL_RESTOCK'
                        )
                    ),
    created_at      TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inventory_ledger_product_id
    ON inventory_ledger (product_id, id DESC);

CREATE INDEX IF NOT EXISTS idx_inventory_ledger_order_id
    ON inventory_ledger (order_id);
